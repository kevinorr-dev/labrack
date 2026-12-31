#!/usr/bin/env python3
"""state.json: replaced in one step that survives a crash, and who owns the operation it names."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ansible/plugins/module_utils"))
from labrack import Failure, state  # noqa: E402


class State(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        state.write(self.path, {"schema_version": 1, "n": 1})

    def test_each_write_is_synced_and_then_renamed(self):
        steps, real = [], {name: getattr(os, name) for name in ("fsync", "rename")}

        def fsync(fd):
            target = os.readlink(f"/proc/self/fd/{fd}")
            steps.append(("fsync", Path(target).name, state.read(self.path)["n"]))
            real["fsync"](fd)

        def rename(old, new):
            self.assertEqual(json.loads(Path(old).read_text())["n"], 2)
            steps.append(("rename", Path(new).name, state.read(self.path)["n"]))
            real["rename"](old, new)
        with unittest.mock.patch.multiple(os, fsync=fsync, rename=rename):
            state.write(self.path, {"schema_version": 1, "n": 2})
        self.assertEqual(steps, [("fsync", ".state.json.tmp", 1), ("rename", "state.json", 1),
                                 ("fsync", self.path.parent.name, 2)])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_crash_before_the_rename_keeps_the_old_state(self):
        for name in ("fsync", "rename"):
            with unittest.mock.patch.object(os, name, side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                state.write(self.path, {"schema_version": 1, "n": 2})
            self.assertEqual(state.read(self.path)["n"], 1)
        state.write(self.path, {"schema_version": 1, "n": 3})  # what the crash left is not in the way
        self.assertEqual([path.name for path in self.path.parent.iterdir()], ["state.json"])

    def test_only_a_missing_file_is_no_state(self):
        for text in ("", "{", "[]", "{}", '{"schema_version": 2}'):
            self.path.write_text(text)
            with self.assertRaises(Failure):
                state.read(self.path)
        self.path.unlink()
        self.assertIsNone(state.read(self.path))

    def test_an_operation_is_active_only_while_its_own_process_runs(self):
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        owner = {**state.owner(), "pid": child.pid, "started": state._started(child.pid)}
        self.assertTrue(state.is_active({"owner": owner}))
        for changed in ({"started": owner["started"] - 1}, {"boot_id": "an earlier boot"}, {"pid": None}):
            self.assertFalse(state.is_active({"owner": owner | changed}), "a PID used again, or before a reboot")
        self.assertFalse(state.is_active({}))
        child.kill()
        child.wait()
        self.assertFalse(state.is_active({"owner": owner}))

    def test_orphans_end(self):
        orphan = subprocess.Popen(["sh", "-c", "sleep 60; :"], env={**os.environ, state.MARK: "one"},
                                  start_new_session=True)
        other = subprocess.Popen(["sleep", "60"], env={**os.environ, state.MARK: "other"})
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        state.kill_orphans("one")
        self.assertEqual(orphan.wait(5), -9)
        self.assertIsNone(other.poll())


if __name__ == "__main__":
    unittest.main()
