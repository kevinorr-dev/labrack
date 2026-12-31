"""Every app in the catalog: one manifest for each ID, a valid manifest, and a role that Ansible accepts and renders.

`problems()` does the checks. The suite runs it on this checkout, which must have none, and on copies broken in one way
each, where it must say what is wrong. An app's own cases are in its role's tests/<app>.yml.
"""
import functools
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from fake import compose
from labrack import Failure, manifest, paths
from labrack.instance import Instance
from unit.guest import MAILPIT, ROOT

ROLE_FILES = ["README.md", "defaults/main.yml", "tasks/main.yml", "tasks/docker.yml", "tasks/backup.yml",
              "tasks/restore.yml", "templates/docker-compose.yml.j2"]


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


@functools.cache
def ansible():
    """The parts of Ansible that parse a playbook, set up as rack-engine runs it."""
    home = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, home)
    settings = {"ANSIBLE_CONFIG": str(ROOT / "ansible/ansible.cfg"), "ANSIBLE_HOME": home,
                "ANSIBLE_COLLECTIONS_PATH": str(Path(sys.prefix).parent / "collections")}
    # While it loads, it runs ldconfig to find a C library and, on some builds of Python, ip to find a MAC address, and
    # one of its libraries tries the network.
    with patch.dict(os.environ, settings), patch("ctypes.util.find_library", return_value=None), \
            patch("uuid.getnode", return_value=1), patch("socket.getaddrinfo", return_value=[]):
        from ansible.errors import AnsibleError
        from ansible.inventory.manager import InventoryManager
        from ansible.parsing.dataloader import DataLoader
        from ansible.playbook import Playbook
        from ansible.playbook.play import Play
        from ansible.plugins.loader import init_plugin_loader
        from ansible.vars.manager import VariableManager
        init_plugin_loader([])
    return SimpleNamespace(AnsibleError=AnsibleError, DataLoader=DataLoader, InventoryManager=InventoryManager,
                           Play=Play, Playbook=Playbook, VariableManager=VariableManager)


def syntax(engine):
    """Every playbook, shared task file and role task file as Ansible parses it, with its modules looked up."""
    parts = ansible()
    loader = parts.DataLoader()
    variables = parts.VariableManager(loader, parts.InventoryManager(loader, sources=["localhost,"]))
    variables.extra_vars.update(dict.fromkeys(("labrack_app", "labrack_instance", "labrack_step"), "x"))
    options, found = {"variable_manager": variables, "loader": loader}, []
    parse = {path: lambda path=path: parts.Playbook.load(str(path), **options)
             for path in sorted((engine / "ansible/playbooks").glob("*.yml"))}
    for path in [*sorted((engine / "ansible/tasks").glob("*.yml")),
                 *sorted((engine / "ansible/roles").glob("*/*/tasks/*.yml"))]:
        role = {"name": str(path.parent.parent), "tasks_from": path.stem}
        task = {"import_role": role} if "roles" in path.relative_to(engine).parts else {"import_tasks": str(path)}
        play = {"name": "gate", "hosts": "localhost", "tasks": [task]}
        parse[path] = lambda play=play: parts.Play().load(play, **options).compile()
    for path, load in parse.items():
        try:
            load()
        except parts.AnsibleError as error:
            found.append(f"{path.relative_to(engine)}: Ansible refuses it: {error}")
    return found


def renders(engine, path):
    app, role = path.stem, path.parent.parent
    where, found = f"{role.relative_to(engine)}/tests/{app}.yml", []
    try:
        cases = yaml.safe_load((role / f"tests/{app}.yml").read_text())
        assert cases and all(case["name"] for case in cases)
    except (OSError, yaml.YAMLError, AssertionError, TypeError, KeyError) as error:
        return [f"{where}: must list cases that each have a name: {error!r}"]
    described = manifest.load(engine, app)[0]
    artifacts = {name: {"type": "oci", "image": item["image"], "tag": "v1.2.3", "digest": "sha256:" + "0" * 64}
                 for name, item in described["components"].items() if item["type"] == "oci"}
    with tempfile.TemporaryDirectory() as work, patch.object(paths, "APPS", Path(work)):
        for number, case in enumerate(cases):
            inst = Instance(app, f"case-{number}", engine, None)
            inst.dir.mkdir(parents=True)
            for name in ("settings", "secrets"):
                (inst.dir / f"{name}.yml").write_text(yaml.safe_dump(case.get(name) or {}))
            for restart in ("no", "unless-stopped"):
                try:
                    variables = inst.variables(engine, "v1.2.3", artifacts)
                    text = compose.render(role, variables | {"labrack_restart": restart} | (case.get("facts") or {}))
                    problem = rendered(compose.load(text), restart, described, variables, inst.dir, case)
                except Failure as error:
                    problem = [str(error)]
                found += [f"{where}: {case['name']}: restart {restart}: {line}" for line in problem]
    return found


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


def rendered(composed, restart, described, variables, directory, case):
    """What is wrong with a rendered Compose file, by the rules every app shares and by the case."""
    services = composed["services"].values()
    found = missing(case.get("expect") or {}, composed)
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
        if any(value in text for text in strings(composed)):
            found.append(f"holds the value of secret {name}")
    return found


class Catalog(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.engine = self.temp / "v0.1.0"
        shutil.copytree(ROOT / "ansible", self.engine / "ansible", ignore=shutil.ignore_patterns("plugins"))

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
        self.reports(f"{MAILPIT}/tasks/restore.yml: Ansible refuses it", "labrack_no_such_module")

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
        described, file = manifest.load(self.engine, "mailpit")[0], self.temp / "file.yml"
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
