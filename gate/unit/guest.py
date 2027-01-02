"""A guest in a temporary directory, on which the shim and the engine run in this process with every fake."""
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fake.ansible import Ansible
from fake.docker import Docker, Killed, database, tag
from fake.web import Web
from fake.zstd import Zstd
from labrack import Failure, HandOver, cli, fetch, interrupts, paths, resolve, runtime, state
from labrack.instance import Instance
from labrack.outside import Outside

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "docker.io/axllent/mailpit"
PASSWORD = "admin:pa$$w'ord-9\"x"
MAILPIT = "ansible/roles/email-testing/mailpit"


def fail(message):
    raise Failure(message)


def kill(*_):
    raise Killed


def terminate(*_):
    signal.raise_signal(signal.SIGTERM)


def copy_engine(target):
    """What of this checkout an engine release needs here."""
    shutil.copytree(ROOT / "bin", target / "bin", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "ansible/roles", target / "ansible/roles")
    (target / "ansible/collections").mkdir()
    for name in runtime.PINS:
        shutil.copy2(ROOT / name, target / name)
    return target


def add_mount_app(engine):
    """Add an app `notes` that uses a host directory outside its instance, which Mailpit does not."""
    role = engine / "ansible/roles/test/notes"
    shutil.copytree(engine / MAILPIT, role)
    text = (role / "apps/mailpit.yml").read_text()
    (role / "apps/mailpit.yml").unlink()
    (role / "apps/notes.yml").write_text(text.replace("settings:\n", """settings:
  library:
    type: path
    default: ""
    description: Directory with the notes
""", 1))
    template = role / "templates/docker-compose.yml.j2"
    template.write_text(template.read_text().replace("    volumes:\n", """    volumes:
      - type: bind
        source: {{ labrack_settings.library | compose_string }}
        target: /library
""", 1))


def load_shim(path, prefix):
    """bin/rack as a module, for a guest under that prefix."""
    loader = importlib.machinery.SourceFileLoader("rack", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("rack", loader))
    with patch.dict(os.environ, {"LABRACK_PREFIX": str(prefix)}):
        loader.exec_module(module)
    module.__file__ = str(path)
    return module


class Guest:
    def __init__(self, root, release="v0.1.0"):
        self.root = root
        self.opt = root / "opt/labrack"
        self.engine = copy_engine(self.opt / "engine" / release)
        (self.opt / "runtime").mkdir()
        self.shim = root / "usr/local/bin/rack"
        self.shim.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "bin/rack", self.shim)
        self.web, self.docker, self.zstd = Web(), Docker(lambda: self.operation().get("stage")), Zstd()
        self.ansible = Ansible(self.docker, self.web, self.zstd)
        self.outside = Outside(self.ansible, self.docker, self.web, self.zstd)
        self.ports, self.processes = {}, 0

    def paths(self):
        """Where labrack.paths has to point for this guest."""
        return {"PREFIX": self.root, "OPT": self.opt, "APPS": self.opt / "apps", "ENGINES": self.opt / "engine",
                "RUNTIMES": self.opt / "runtime", "LOGS": self.root / "var/log/labrack",
                "DOCKER": self.root / "var/lib/docker"}

    def rack(self, *args, stdin="", out=None):
        """Run a command as a process of its own would. Killed goes through, as nothing then ends the command."""
        out, err, code = out or io.StringIO(), io.StringIO(), 0
        self.processes += 1
        # What an earlier process left in state.json isn't this one's.
        me, before = {"pid": os.getpid(), "started": self.processes, "boot_id": "this one"}, state.owner
        state.owner = lambda: me
        umask, handlers = os.umask(0o077), {number: signal.getsignal(number) for number in interrupts.SIGNALS}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                patch.object(sys, "stdin", io.StringIO(stdin)):
            try:
                self._shim([str(arg) for arg in args])
            except SystemExit as end:
                code = end.code if isinstance(end.code, int) else 0 if end.code is None else 1
                if code and not isinstance(end.code, int):
                    print(end.code, file=sys.stderr)
            finally:
                state.owner = before
                os.umask(umask)
                for number, handler in handlers.items():
                    signal.signal(number, handler)
        return SimpleNamespace(returncode=code, stdout=getattr(out, "getvalue", str)(), stderr=err.getvalue())

    def _shim(self, args):
        shim = load_shim(self.shim, self.root)

        def child(command):
            try:
                self.engine_main(command)
            except (Failure, OSError) as error:
                print(f"rack: {error}", file=sys.stderr)
                return SimpleNamespace(returncode=1)
            return SimpleNamespace(returncode=0)
        with patch.object(shim, "run", lambda command: sys.exit(child(command).returncode)), \
                patch.object(shim, "subprocess", SimpleNamespace(run=child)):
            shim.main(args)

    def engine_main(self, command):
        """What cli.main() does with a rack-engine command line, and then the engine that it hands over to."""
        program, *given = command
        engine = Path(program).parents[1]
        args = cli.arguments().parse_args(given)
        cli.prepared(args, engine, self.outside)
        named = bool(args.app)
        try:
            cli.run(args, engine, self.outside)
        except HandOver as other:
            self.engine_main([other.program, *given, *([] if named or not args.app else ["--app", args.app])])

    def instance(self, name="default", app="mailpit"):
        return Instance(app, name, self.engine, self.outside)

    def publish(self, *tags, **options):
        """Release Mailpit versions, in the order given, with their images."""
        self.web.releases("axllent/mailpit", list(tags))
        for version in tags:
            self.docker.registry.append(f"{IMAGE}:{version}@{self.web.image(version, **options)}")

    def publish_engine(self, tag="v0.2.0", change=lambda tree: None):
        """Release this checkout, with a change, as an engine. Returns its release, as GitHub's API has it."""
        with tempfile.TemporaryDirectory() as work:
            tree = copy_engine(Path(work))
            change(tree)
            release = self.web.engine(tag, {path.name: path for path in tree.iterdir()})
        self.web.releases("kevinorr-dev/labrack", ["v0.0.9", release])
        return release

    def dir(self, instance="default", app="mailpit"):
        return self.opt / "apps" / app / instance

    def state(self, instance="default"):
        return json.loads((self.dir(instance) / "state.json").read_text())

    def operation(self, instance="default", app="mailpit"):
        try:
            return json.loads((self.dir(instance, app) / "state.json").read_text()).get("pending_operation") or {}
        except FileNotFoundError:
            return {}

    def settings(self, instance="default", secrets=None, app="mailpit", **settings):
        """Stage settings.yml as `labrack` does, with ports that no other instance has."""
        first = 20000 + 2 * len(self.ports)
        ports = self.ports.setdefault(instance, {"http_port": first, "smtp_port": first + 1})
        directory = self.dir(instance, app)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "settings.yml").write_text(json.dumps(ports | settings, ensure_ascii=False))
        if secrets is not None:
            (directory / "secrets.yml").write_text(json.dumps(secrets))

    def container(self, instance="default", app="mailpit"):
        return self.docker.containers.get(f"labrack-{app}-{instance}-mailpit-1")

    def send(self, subject, instance="default"):
        path = database(self.container(instance))
        found = json.loads(path.read_text())
        path.write_text(json.dumps(found | {"messages": [*found["messages"], subject]}))

    def app(self, instance="default", password=None):
        """What the running app says about itself, or None when it isn't running or wants the password."""
        container = self.container(instance)
        if not container or not container["running"]:
            return None
        if file := container["environment"].get("MP_UI_AUTH_FILE"):
            if Path(container["volumes"][file]).read_text().strip() != password:
                return None
        return {"version": tag(container), "label": container["environment"]["MP_LABEL"],
                "messages": json.loads(database(container).read_text())["messages"]}

    def bundles(self, pattern="*", instance="default", app="mailpit"):
        return sorted((self.dir(instance, app) / "backups").glob(pattern))

    def tree(self):
        """Every file of the guest that rack may change, with its content, to compare before and after."""
        found = {}
        for top in (self.opt / "apps", self.opt / "engine", self.root / "usr", self.root / "var"):
            for path in top.rglob("*") if top.exists() else []:
                found[str(path)] = (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
        return found

    def containers(self):
        """The containers as they are now, to compare with later."""
        return {name: dict(container) for name, container in self.docker.containers.items()}


class GuestCase(unittest.TestCase):
    """One guest for each test."""
    maxDiff = None

    def setUp(self, release="v0.1.0"):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="labrack-gate-"))).resolve()
        self.guest = Guest(self.root, release)
        self.web, self.docker = self.guest.web, self.guest.docker
        self.enterContext(patch.multiple(paths, **self.guest.paths()))
        self.guest.ansible.ensure(self.guest.engine)
        self.enterContext(patch.multiple(resolve, GITHUB_API=self.web.url, DOCKER_HUB=self.web.url))
        self.enterContext(patch.multiple(fetch, ATTEMPTS=1))
        self.enterContext(patch.object(os, "sync"))  # it would wait for every disk of this machine
        self.addCleanup(os.umask, os.umask(0o077))

    def start_over(self, release="v0.1.0"):
        """A new guest, for the next case of a test."""
        self.doCleanups()
        self.setUp(release)

    def command(self, *args, inst=None):
        """Run a command in this process on an instance, whatever it has read already, and let its errors through."""
        args = cli.arguments().parse_args([str(arg) for arg in args])
        from labrack import backup, install, recovery, remove, restore, update
        with contextlib.redirect_stdout(io.StringIO()):
            {"install": install.install, "update": update.update, "backup": backup.backup, "restore": restore.restore,
             "remove": remove.remove, "recover": recovery.recover_command}[args.command](
                 inst or self.guest.instance(), args)

    def ok(self, done):
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def fails(self, done, *texts):
        self.assertNotEqual(done.returncode, 0, done.stdout)
        for text in texts:
            self.assertIn(text, done.stderr, done.stdout)
        return done

    def faults(self, match, do, stage=None):
        self.docker.faults = [{"match": match, "do": do, "stage": stage}]

    def killed(self, *args):
        """Run rack, which something has been set to kill."""
        with self.assertRaises(Killed):
            self.guest.rack(*args)
        self.docker.faults, self.guest.zstd.act = [], lambda: None
        self.guest.ansible.before, self.guest.ansible.after = {}, {}

    def install(self, version="v1.0.0", instance="default", **settings):
        self.guest.publish(version)
        self.guest.settings(instance, **settings)
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", instance))

    def leaves_nothing_behind(self, instance="default"):
        """No partial bundle, staging directory or temporary file is left in the instance."""
        left = [path.name for path in self.guest.dir(instance).rglob("*")
                if path.name.startswith(".") or path.name.endswith((".part", ".tmp"))]
        self.assertEqual(left, [])

    def serves(self, version, *messages):
        self.assertEqual({key: (self.guest.app() or {}).get(key) for key in ("version", "messages")},
                         {"version": version, "messages": list(messages)})

    def settled(self, version, engine="v0.1.0"):
        """The instance is in a finished state on this version, and stays on it over a reboot."""
        found = self.guest.state()
        self.assertEqual({key: found.get(key) for key in ("status", "app_version", "engine_release",
                                                          "pending_operation")},
                         {"status": "installed", "app_version": version, "engine_release": engine,
                          "pending_operation": None})
        self.assertIn(found["artifacts"]["mailpit"]["digest"], self.guest.container()["image"])
        self.leaves_nothing_behind()
        self.docker.reboot()
        self.assertEqual(self.guest.app()["version"], version)


def unbundled(path):
    """The entries of a bundle, which the fake Zstd leaves as they are: {name: content}, None for what is no file."""
    with tarfile.open(path) as tar:
        return {member.name: tar.extractfile(member).read() if member.isreg() else None for member in tar}


def rebundled(source, target, change=lambda meta: None, extra=None, replace=None):
    """Copy a bundle with bundle.json changed, files replaced, and extra files added, which it lists as it should.

    An extra file whose content is None is a directory.
    """
    def add(tar, info, content):
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    with tarfile.open(source) as old, tarfile.open(target, "w", format=tarfile.PAX_FORMAT) as new:
        for member in old:
            if member.name in (replace or {}):
                add(new, member, replace[member.name])
                continue
            if member.name != "bundle.json":
                new.addfile(member, old.extractfile(member))
                continue
            meta = json.loads(old.extractfile(member).read())
            for name, content in (extra or {}).items():
                info = tarfile.TarInfo(name)
                if content is None:
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    new.addfile(info)
                    meta["entries"][name] = {"type": "dir"}
                    continue
                add(new, info, content)
                meta["entries"][name] = listed(content)
            change(meta)
            add(new, member, json.dumps(meta).encode())
    return target


def listed(content):
    """How bundle.json lists a file with this content."""
    return {"type": "file", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}
