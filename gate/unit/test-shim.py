"""bin/rack: which engine it hands a command to, and how it updates itself."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from labrack import engines, paths, state
from unit.guest import ROOT, load_shim

SHIM = ROOT / "bin/rack"


class Shim(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.opt = self.root / "opt/labrack"
        self.rack = self.root / "rack"
        shutil.copy2(SHIM, self.rack)
        for release in ("v0.9.0", "v0.10.0-rc.2", "v0.10.0-rc.10"):
            self.engine(release)

    def engine(self, release, shim=None):
        script = self.opt / "engine" / release / "bin/rack-engine"
        script.parent.mkdir(parents=True)
        script.touch()
        (script.parent / "rack").write_text(shim or SHIM.read_text())

    def state(self, app="mailpit", instance="default", **values):
        path = self.opt / "apps" / app / instance / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": 1, "engine_release": "v0.9.0"} | values))
        return path

    def run_rack(self, *args):
        """Run it with engines that print their release and arguments, and exit with 7."""
        def engine(command):
            print(f"{Path(command[0]).parents[1].name}:{' '.join(command[1:])}")
            return SimpleNamespace(returncode=7)
        shim, out, err = load_shim(self.rack, self.root), io.StringIO(), io.StringIO()
        with patch.object(shim, "run", lambda command: sys.exit(engine(command).returncode)), \
                patch.object(shim, "subprocess", SimpleNamespace(run=engine)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ended:
            shim.main(list(args))
        code = ended.exception.code
        if isinstance(code, str):  # as Python itself ends with it
            code = print(code, file=err) or 1
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def goes_to(self, expected, *args):
        done = self.run_rack(*args)
        self.assertEqual((done.returncode, done.stdout.strip()), (7, expected), done.stderr)

    def refuses(self, text, *args):
        done = self.run_rack(*args)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn(text, done.stderr)

    def test_dispatches_by_the_state_of_the_named_instance(self):
        self.state()
        self.state(instance="two", engine_release="v0.10.0-rc.2")
        self.goes_to("v0.9.0:update --app mailpit --check", "update", "--app", "mailpit", "--check")
        self.goes_to("v0.10.0-rc.2:backup --app=mailpit --instance=two --output a b",
                     "backup", "--app=mailpit", "--instance=two", "--output", "a b")

    def test_finds_the_only_instance_and_asks_when_there_are_more(self):
        self.refuses("no app instance", "update")
        self.state(instance="two", engine_release="v0.10.0-rc.2")
        self.goes_to("v0.10.0-rc.2:update --app mailpit --instance two", "update")
        self.state()
        self.refuses("mailpit/default, mailpit/two", "update")

    def test_status_asks_each_instances_own_engine(self):
        self.assertEqual(self.run_rack("status").stdout, "rack: no app is installed\n")
        self.state()
        self.state(app="notes", engine_release="v0.10.0-rc.2")
        self.goes_to("v0.9.0:status --app mailpit --instance default\n"
                     "v0.10.0-rc.2:status --app notes --instance default", "status")

    def test_first_install_and_restore_use_the_newest_engine(self):
        self.goes_to("v0.10.0-rc.10:install --app mailpit", "install", "--app", "mailpit")
        self.goes_to("v0.10.0-rc.10:restore b.tar.zst", "restore", "b.tar.zst")
        self.goes_to("v0.10.0-rc.10:--help", "--help")
        self.refuses("no app instance mailpit/default", "remove", "--app", "mailpit")
        self.state()
        self.state(app="notes")
        self.goes_to("v0.10.0-rc.10:prepare", "prepare")

    def test_an_engine_whose_name_is_no_version_is_not_the_newest(self):
        for release in ("v0.10.0", "v09.0.0", "v9.00.0", "v9.0.0-01", "v9.0"):
            self.engine(release)
        self.goes_to("v0.10.0:install --app mailpit", "install", "--app", "mailpit")

    def test_refuses_a_state_it_cannot_trust(self):
        self.state(schema_version=2)
        self.refuses("schema_version 2", "update")
        self.state(engine_release="../../tmp")
        self.refuses("invalid engine_release", "update")
        self.state(engine_release="v3.0.0")
        self.refuses("engine v3.0.0 is not installed", "update")
        self.state().write_text("{")
        self.refuses("can't be read", "update")
        self.refuses("is not a name", "update", "--app", "../x")

    def test_refuses_an_empty_name(self):
        self.state()
        for verb in ("install", "status", "update", "restore", "remove"):
            for name in ("--app", "--instance"):
                self.refuses(f"{name} is empty", verb, f"{name}=")
                self.refuses(f"{name} is empty", verb, name, "")
        self.refuses("--instance is empty", "remove", "--app", "mailpit", "--instance=", "--purge-data")

    def shim(self, version, schemas):
        text = SHIM.read_text()
        changed = text.replace("SHIM_VERSION = 1 ", f"SHIM_VERSION = {version} ").replace(
            "SCHEMA_VERSIONS = (1,)", f"SCHEMA_VERSIONS = {schemas}")
        self.assertNotEqual(changed, text)
        return changed

    def test_updates_itself_only_to_a_newer_compatible_shim(self):
        original = self.rack.read_text()
        for release, version, schemas in (("v1.0.0", 0, (1, 2)), ("v2.0.0", 2, (2,)), ("v3.0.0", 1, (1, 2))):
            self.engine(release, self.shim(version, schemas))
            self.state(engine_release=release)
            self.run_rack("update")
            self.assertEqual(self.rack.read_text(), original, release)
        newer = self.shim(2, (1, 2))
        self.engine("v4.0.0", newer)
        self.state(engine_release="v4.0.0")
        for args in (("update", "--check"), ("status",), ("backup",)):
            self.run_rack(*args)
            self.assertEqual(self.rack.read_text(), original, args)
        self.goes_to("v4.0.0:update --app mailpit --instance default", "update")
        self.assertEqual(self.rack.read_text(), newer)
        self.assertEqual(self.rack.stat().st_mode & 0o777, 0o755)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["opt", "rack"])
        self.goes_to("v4.0.0:update --app mailpit --instance default", "update")

    def writers(self):
        """The two that replace the shim, as {name: function(release)}: both loaded while version 1 was installed."""
        installed = self.root / "usr/local/bin/rack"
        installed.parent.mkdir(parents=True)
        shutil.move(self.rack, installed)
        self.rack = installed
        shim = load_shim(installed, self.root)
        for name, value in (("PREFIX", self.root), ("ENGINES", self.opt / "engine")):
            self.enterContext(patch.object(paths, name, value))
        return {"rack": shim.update_self, "rack-engine": lambda name: engines.update_shim(self.opt / "engine" / name)}

    def test_a_late_writer_keeps_a_newer_shim(self):
        original, newer = self.rack.read_text(), self.shim(3, (1, 2))
        self.engine("v2.0.0", self.shim(2, (1, 2)))
        self.engine("v3.0.0", newer)
        self.engine("v4.0.0", self.shim(4, (1,)))  # newer still, but it can't read all that version 3 can
        for name, write in self.writers().items():
            with self.subTest(name):
                self.rack.write_text(original)
                for release in ("v3.0.0", "v2.0.0", "v4.0.0"):
                    write(release)
                    self.assertEqual(self.rack.read_text(), newer, release)

    def test_writers_take_turns(self):
        """One that comes while another holds the directory waits, and then goes by what is installed by then."""
        original, newer = self.rack.read_text(), self.shim(3, (1,))
        self.engine("v2.0.0", self.shim(2, (1,)))
        for name, write in self.writers().items():
            with self.subTest(name):
                self.rack.write_text(original)
                with state.locked(self.rack.parent):
                    late = threading.Thread(target=write, args=["v2.0.0"])
                    late.start()
                    late.join(0.5)
                    self.assertTrue(late.is_alive())
                    self.assertEqual(self.rack.read_text(), original)
                    self.rack.write_text(newer)
                late.join()
                self.assertEqual(self.rack.read_text(), newer)

    def test_an_unreadable_newer_shim_is_a_warning(self):
        self.engine("v4.0.0", "not python (")
        self.state(engine_release="v4.0.0")
        done = self.run_rack("update")
        self.assertEqual(done.returncode, 7)
        self.assertIn("warning", done.stderr)
