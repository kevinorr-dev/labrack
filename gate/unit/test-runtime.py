"""Engines and their runtimes, when two runs prepare the same one. Nothing is downloaded or built here."""
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from labrack import Failure, engines, fetch, paths, runtime
from unit.guest import ROOT


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for name in ("RUNTIMES", "ENGINES"):
            (root / name).mkdir()
            self.enterContext(patch.object(paths, name, root / name))
        self.final = runtime.path(ROOT)
        self.enterContext(patch.object(fetch, "download", lambda *_: None))
        self.enterContext(patch("builtins.print"))
        self.enterContext(patch.object(os, "sync"))

    def build(self, meanwhile=lambda: None):
        """Prepare the runtime, with commands that only make the venv's directory, and something else going on."""
        def run(command, _):
            if "venv" in command:
                (command[-1] / "bin").mkdir(parents=True)
                (command[-1] / "bin/python").write_text(str(os.getpid()))
            if "galaxy" in command:
                meanwhile()
        with patch.object(runtime, "_run", run):
            runtime.ensure(ROOT, None)

    def left(self):
        return [path.name for path in paths.RUNTIMES.iterdir()]

    def test_the_second_of_two_builders_keeps_the_first_ones_runtime(self):
        opened = []

        def other_run():
            self.assertFalse(runtime.is_ready(ROOT))
            with patch.object(os, "getpid", return_value=os.getppid()):  # another process has another PID
                self.build()
            self.assertTrue(runtime.is_ready(ROOT))
            opened.append((self.final.stat().st_ino, (self.final / "venv/bin/python").read_text()))
        self.build(other_run)
        self.assertEqual((self.final.stat().st_ino, (self.final / "venv/bin/python").read_text()), opened[0])
        self.assertNotEqual(opened[0][1], str(os.getpid()))
        self.assertEqual(self.left(), [self.final.name])

    def test_a_ready_runtime_is_never_taken_away(self):
        """Whatever the second builder does, there is no moment without the runtime the first one finished."""
        rename, seen = Path.rename, []

        def watched(path, target):
            seen.append((path, target))
            return rename(path, target)
        with patch.object(Path, "rename", watched):
            self.build(lambda: (self.final / "venv").mkdir(parents=True) or (self.final / "ready").touch())
        self.assertEqual(seen, [])
        self.assertEqual(self.left(), [self.final.name])

    def test_a_broken_runtime_is_replaced(self):
        (self.final / "venv").mkdir(parents=True)
        (self.final / "half").touch()
        self.build()
        self.assertTrue(runtime.is_ready(ROOT))
        self.assertFalse((self.final / "half").exists())
        self.assertEqual(self.left(), [self.final.name])

    def test_a_build_that_fails_leaves_nothing(self):
        def fail():
            raise Failure("no")
        with self.assertRaises(Failure):
            self.build(fail)
        self.assertEqual(self.left(), [])

    def test_two_updates_unpack_the_same_engine(self):
        final = paths.ENGINES / "v0.2.0"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("rack", "rack-engine"):
            (root / "bin").mkdir(exist_ok=True)
            (root / "bin" / name).touch()
        (root / "ansible").mkdir()
        (root / "ansible/engine.json").write_text(f'{{"contract": {engines.CONTRACT}}}')

        def download(_, __, path, *___):
            with tarfile.open(path, "w") as tar:
                for child in root.iterdir():
                    tar.add(child, child.name)
            shutil.copytree(root, final)  # the other update is done just before this one
            (final / "first").touch()
        release, ansible = {"release": "v0.2.0", "url": "", "sha256": "", "size": 0}, Mock()
        with patch.object(fetch, "download", download):
            self.assertEqual(engines.install(release, "id", None, ansible), final)
        ansible.ensure.assert_called_once_with(final)
        self.assertTrue((final / "first").exists())
        self.assertEqual([path.name for path in paths.ENGINES.iterdir()], ["v0.2.0"])
