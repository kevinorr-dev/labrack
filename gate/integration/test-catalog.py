#!/usr/bin/env python3
"""Every app in the catalog: one manifest for each ID, a valid manifest, and a role that Ansible accepts and renders.

`problems()` does the checks. The suite runs it on this checkout, which must have none, and on copies broken in one way
each, where it must say what is wrong. An app's own cases are in its role's tests/<app>.yml.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import harness

TEMP = tempfile.TemporaryDirectory()
PREFIX = Path(TEMP.name).resolve()
os.environ["LABRACK_PREFIX"] = str(PREFIX)

import yaml  # noqa: E402
from labrack import Failure, manifest, runtime  # noqa: E402

LOADER = importlib.machinery.SourceFileLoader("rack_engine", str(harness.ROOT / "bin/rack-engine"))
rack_engine = importlib.util.module_from_spec(importlib.util.spec_from_loader("rack_engine", LOADER))
LOADER.exec_module(rack_engine)

ROLE_FILES = ["README.md", "defaults/main.yml", "tasks/main.yml", "tasks/docker.yml", "tasks/backup.yml",
              "tasks/restore.yml", "templates/docker-compose.yml.j2"]
MAILPIT = "ansible/roles/email-testing/mailpit"
RENDER = """
- hosts: localhost
  tasks:
    - ansible.builtin.include_role:
        name: "{{ labrack_role }}"
      vars:
        labrack_state: present
        labrack_restart: "{{ item }}"
      loop: ["no", unless-stopped]
"""


def problems(engine):
    """What is wrong with the catalog of an engine, as readable lines."""
    found, manifests = [], sorted((engine / "ansible/roles").glob("*/*/apps/*"))
    if not manifests:
        return ["there is no manifest"]
    for path in manifests:
        if path.suffix != ".yml":
            found.append(f"{path.relative_to(engine)}: is not a manifest: apps/ holds <app>.yml files only")
            continue
        try:
            manifest.load(engine, path.stem)
        except Failure as error:
            found.append(str(error))
    if found:
        return list(dict.fromkeys(found))
    for role in sorted({path.parent.parent for path in manifests}):
        found += [f"{role.relative_to(engine)}: has no {name}" for name in ROLE_FILES if not (role / name).is_file()]
    found = found or syntax(engine)
    for path in [] if found else manifests:
        found += renders(engine, path)
    return found


def syntax(engine):
    """Every playbook, shared task file and role task file as Ansible parses it, with its modules looked up."""
    tasks = [{"ansible.builtin.import_tasks": str(path)} for path in sorted((engine / "ansible/tasks").glob("*.yml"))]
    for path in sorted((engine / "ansible/roles").glob("*/*/tasks/*.yml")):
        tasks.append({"ansible.builtin.import_role": {"name": str(path.parent.parent), "tasks_from": path.stem}})
    everything = engine / "ansible/playbooks/gate-everything.yml"
    everything.write_text(json.dumps([{"hosts": "localhost", "tasks": tasks}]))
    names = dict.fromkeys(("labrack_app", "labrack_instance", "labrack_step"), "x")
    env = {**os.environ, "ANSIBLE_CONFIG": str(engine / "ansible/ansible.cfg"), "ANSIBLE_HOME": str(PREFIX / "home"),
           "ANSIBLE_COLLECTIONS_PATH": str(harness.RUNTIME / "collections"), "PYTHONWARNINGS": "ignore"}
    books = sorted((engine / "ansible/playbooks").glob("*.yml"))
    done = subprocess.run([harness.PYTHON, "-m", "ansible", "playbook", "--syntax-check", "-e", json.dumps(names),
                           *books], env=env, capture_output=True, text=True)
    everything.unlink()
    return [f"ansible-playbook --syntax-check: {done.stdout[-1500:]}{done.stderr[-1500:]}"] if done.returncode else []


def renders(engine, path):
    app, role = path.stem, path.parent.parent
    where = f"{role.relative_to(engine)}/tests/{app}.yml"
    try:
        cases = yaml.safe_load((role / f"tests/{app}.yml").read_text())
        assert cases and all(case["name"] for case in cases)
    except (OSError, yaml.YAMLError, AssertionError, TypeError, KeyError) as error:
        return [f"{where}: must list cases that each have a name: {error!r}"]
    playbook = engine / "ansible/playbooks/gate-render.yml"
    playbook.write_text(RENDER)
    found = []
    for number, case in enumerate(cases):
        inst = rack_engine.Instance(app, f"case-{number}")
        inst.dir.mkdir(parents=True)
        for name in ("settings", "secrets"):
            (inst.dir / f"{name}.yml").write_text(yaml.safe_dump(case.get(name) or {}))
        described = manifest.load(engine, app)[0]
        artifacts = {name: {"type": "oci", "image": item["image"], "tag": "v1.2.3", "digest": "sha256:" + "0" * 64}
                     for name, item in described["components"].items() if item["type"] == "oci"}
        try:
            variables = inst.variables(engine, "v1.2.3", artifacts)
            inst.play("gate-render", "render", engine, log=False,
                      **variables | {"labrack_tasks": str(harness.ROOT / "gate/render")})
            for restart in ("no", "unless-stopped"):
                text = (inst.dir / f"{restart}.yml").read_text()
                problem = rendered(text, restart, described, variables, inst.dir, case)
                found += [f"{where}: {case['name']}: restart {restart}: {line}" for line in problem]
        except Failure as error:
            found.append(f"{where}: {case['name']}: {error}")
        shutil.rmtree(inst.dir)
    playbook.unlink()
    return found


def expanded(value):
    """A Compose value as Compose reads it: $$ is a $, and a lone $ would be a variable."""
    if isinstance(value, dict):
        return {key: expanded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expanded(item) for item in value]
    if isinstance(value, str) and "$" in value.replace("$$", ""):
        raise Failure(f"Compose would expand the $ in {value!r}; use the compose_string filter")
    return value.replace("$$", "$") if isinstance(value, str) else value


def strings(value):
    """Every string in a value, at any depth."""
    if isinstance(value, dict | list):
        items = [*value, *value.values()] if isinstance(value, dict) else value
        return [text for item in items for text in strings(item)]
    return [str(value)]


def missing(expected, actual, where=""):
    """The parts of expected that actual doesn't have."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        return [line for key, item in expected.items() for line in missing(item, actual.get(key), f"{where}.{key}")]
    return [] if expected == actual else [f"{where[1:]} is {actual!r}, not {expected!r}"]


def rendered(text, restart, described, variables, directory, case):
    """What is wrong with a rendered Compose file, by the rules every app shares and by the case."""
    try:
        compose = expanded(yaml.load(text, manifest._Loader))
        services = compose["services"].values()
    except (yaml.YAMLError, AttributeError, KeyError, TypeError) as error:
        return [f"is not a Compose file: {error!r}"]
    found = missing(case.get("expect") or {}, compose)
    images = {f"{item['image']}:{item['tag']}@{item['digest']}" for item in variables["labrack_artifacts"].values()}
    if {service.get("image") for service in services} != images:
        found.append("its images are not the pinned artifacts")
    if any(service.get("restart") != restart for service in services):
        found.append("a service doesn't use labrack_restart")
    if any(service.get("privileged") for service in services):
        found.append("a service is privileged")
    ports = sorted(port for service in services for port in service.get("ports", []))
    if ports != sorted(f"{variables['labrack_ports'][name]}:{port['container']}"
                       for name, port in described["ports"].items()):
        found.append(f"its ports are not the manifest's: {ports}")
    volumes = {(volume["source"], volume["target"]) for service in services for volume in service.get("volumes", [])}
    for name, target in described["volumes"].items():
        if (str(directory / "data" / name), target) not in volumes:
            found.append(f"volume {name} is not mounted at {target}")
    for name, value in (case.get("secrets") or {}).items():
        if any(value in text for text in strings(compose)):
            found.append(f"holds the value of secret {name}")
    return found


class Catalog(harness.unittest.TestCase):
    maxDiff = None

    def test_variables_reach_ansible_as_they_are(self):
        given = {"a": "", "b": "1.10", "c": "yes", "d": "{{ 1 + 1 }}", "e": 5, "f": None, "g": True, "h": "~",
                 "i": {"{{ k }}": ["", "0x10", "{% raw %}", "é \U0001f600 \x7f \u2028 \\u0041 \" ' # : $"]}}
        file, book = Path(TEMP.name) / "vars.yml", Path(TEMP.name) / "book.yml"
        file.write_text(rack_engine.untemplated({"given": given}))
        copy = {"content": "{{ given | to_json }}", "dest": f"{TEMP.name}/out", "mode": "0600"}
        book.write_text(json.dumps([{"hosts": "localhost", "gather_facts": False,
                                     "tasks": [{"ansible.builtin.copy": copy}]}]))
        done = subprocess.run([harness.PYTHON, "-m", "ansible", "playbook", "-e", f"@{file}", book],
                              env={**os.environ, "ANSIBLE_HOME": f"{TEMP.name}/home"}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(json.loads((Path(TEMP.name) / "out").read_text()), given)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.engine = harness.copy_engine(Path(temp.name).resolve() / "v0.1.0")
        (PREFIX / "opt/labrack/runtime").mkdir(parents=True, exist_ok=True)
        link = runtime.path(self.engine)
        if not link.exists():
            link.symlink_to(harness.RUNTIME)

    def edit(self, name, old, new):
        path = self.engine / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))

    def reports(self, *texts):
        found = "\n".join(problems(self.engine))
        for text in texts:
            self.assertIn(text, found)

    def test_this_catalog(self):
        self.assertEqual(problems(self.engine), [])

    def test_two_manifests_with_one_id(self):
        shutil.copytree(self.engine / MAILPIT, self.engine / "ansible/roles/other/role")
        self.reports("app mailpit has 2 manifests", f"{MAILPIT}/apps/mailpit.yml",
                     "ansible/roles/other/role/apps/mailpit.yml")

    def test_invalid_manifests(self):
        path = self.engine / MAILPIT / "apps/mailpit.yml"
        good = path.read_text()
        for old, new, text in [
                ("schema: 1", "schema: 2", "schema must be 1"),
                ("upstream: axllent/mailpit", "", "manifest lacks upstream"),
                ("upstream: axllent/mailpit", "upstream: mailpit", "upstream is not valid"),
                ("schema: 1", "schema: 1\nextra: 1", "unknown key 'extra'"),
                ("schema: 1", "schema: 1\nschema: 1", "not valid YAML"),
                ("docker-lxc", "vm", "targets must list some of docker-lxc"),
                ("setting: http_port", "setting: nothing", "ports.http.setting must name a setting of type port"),
                ("  port: http", "  port: smtp", "health.port must name an http or https port"),
                ("default: 8025", "default: 70000", "settings.http_port.default must be a port"),
                ("min: 0", "min: '0'", "settings.max_messages.min must be an integer"),
                ("min: 0", "min: 10\n    max: 5", "settings.max_messages.min must not exceed max"),
                ("mail: /data", "mail: data", "volumes.mail is not valid"),
                ("homepage:", "homepage: [", "not valid YAML")]:
            with self.subTest(text):
                self.assertIn(old, good)
                path.write_text(good.replace(old, new, 1))
                self.reports(text)
        path.write_text(good)
        path.with_name("Mail_Pit.yml").write_text(good)
        self.reports("'Mail_Pit' is not an app ID")
        path.with_name("Mail_Pit.yml").rename(path.with_name("other.yaml"))
        self.reports("other.yaml: is not a manifest")

    def test_no_manifest_and_a_role_that_lacks_files(self):
        (self.engine / MAILPIT / "tasks/restore.yml").unlink()
        self.reports(f"{MAILPIT}: has no tasks/restore.yml")
        shutil.rmtree(self.engine / MAILPIT)
        self.reports("there is no manifest")

    def test_tasks_ansible_refuses(self):
        self.edit(f"{MAILPIT}/tasks/restore.yml", "labrack_sqlite_check:", "labrack_no_such_module:")
        self.reports("--syntax-check", "labrack_no_such_module")

    def test_templates_that_break(self):
        template = self.engine / MAILPIT / "templates/docker-compose.yml.j2"
        good = template.read_text()
        cases = self.engine / MAILPIT / "tests/mailpit.yml"
        cases.write_text(yaml.safe_dump([case for case in yaml.safe_load(cases.read_text()) if case.get("secrets")]))
        for old, new, text in [
                ("labrack_settings.label |", "labrack_settings.no_such |", "no_such"),
                ("{% endif %}\n    ports:", "    ports:", "Render the Compose file"),
                ("MP_LABEL: {{ labrack_settings.label | compose_string }}", 'MP_LABEL: "{{ labrack_settings.label }}"',
                 "odd text"),
                (" ~ '@' ~ image.digest", "", "its images are not the pinned artifacts"),
                ("restart: {{ labrack_restart | compose_string }}", "restart: always", "doesn't use labrack_restart"),
                ('      - "{{ labrack_settings.smtp_port }}:1025"\n', "", "its ports are not the manifest's"),
                ("/data/mail'", "/mail'", "volume mail is not mounted at /data"),
                ("MP_DATABASE:", "MP_PASSWORD: {{ mailpit_secrets.ui_auth | default('') | compose_string }}\n"
                 "      MP_DATABASE:", "holds the value of secret ui_auth")]:
            with self.subTest(text):
                self.assertIn(old, good)
                template.write_text(good.replace(old, new, 1))
                self.reports(text)
        template.write_text(good)
        cases.write_text("[]")
        self.reports("must list cases")

    def test_lookup_needs_exactly_one(self):
        self.assertEqual(manifest.find(self.engine, "mailpit"), self.engine / MAILPIT / "apps/mailpit.yml")
        for app in ("mail", "mailpi?", "*", "../mailpit", "Mailpit", ""):
            with self.assertRaisesRegex(Failure, "no app|is not an app ID"):
                manifest.find(self.engine, app)

    def test_settings_and_secrets(self):
        described, file = manifest.load(self.engine, "mailpit")[0], Path(TEMP.name) / "file.yml"
        for text, problem in [("http_port: '80'", "http_port must be a port"), ("http_port: true", "must be a port"),
                              ("http_port: 1025", "http_port and smtp_port are both 1025"),
                              ("max_messages: -1", "max_messages must be from 0"),
                              ("label: 7", "label must be a string"),
                              ('label: "a\\nb"', "control characters"), ("nothing: 1", "'nothing' is not a setting"),
                              ("- a", "must be a mapping"), ("label: a\nlabel: b", "not valid YAML at line 2"),
                              ('label: "\\ud83d\\ude00"', "not valid YAML at line 1")]:
            with self.subTest(text):
                file.write_text(text)
                with self.assertRaisesRegex(Failure, re.escape(problem)):
                    manifest.settings(described, file)
        file.write_text("")
        self.assertEqual(manifest.settings(described, file)["http_port"], 8025)
        self.assertEqual(manifest.secrets(described, file), {})
        for text in ("ui_auth: hunter2", "ui_auth: 12:34", "ui_auth: 'a: hunter2'", "ui_auth: ''", "hunter2",
                     "ui_auth: [hunter2", "other: hunter2"):
            with self.subTest(text):
                file.write_text(text)
                with self.assertRaises(Failure) as caught:
                    manifest.secrets(described, file)
                self.assertNotIn("hunter2", str(caught.exception))


if __name__ == "__main__":
    harness.main()
