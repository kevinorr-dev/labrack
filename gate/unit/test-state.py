"""state.json: replaced in one step that survives a crash, and who owns the operation it names."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from labrack import Failure, state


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
        with patch.multiple(os, fsync=fsync, rename=rename):
            state.write(self.path, {"schema_version": 1, "n": 2})
        self.assertRegex(steps[0][1], rf"^\.state\.json\.{os.getpid()}-\d+\.tmp$")
        self.assertEqual(steps, [("fsync", steps[0][1], 1), ("rename", "state.json", 1),
                                 ("fsync", self.path.parent.name, 2)])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_crash_before_the_rename_keeps_the_old_state(self):
        for name in ("fsync", "rename"):
            with patch.object(os, name, side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                state.write(self.path, {"schema_version": 1, "n": 2})
            self.assertEqual(state.read(self.path)["n"], 1)
        state.write(self.path, {"schema_version": 1, "n": 3})  # what the crash left is not in the way
        self.assertEqual([path.name for path in self.path.parent.iterdir()], ["state.json"])

    def test_what_a_killed_writer_left_goes_and_another_ones_file_stays(self):
        ended = int(Path("/proc/sys/kernel/pid_max").read_text()) + 1  # no process has it
        for pid in (ended, os.getppid()):
            (self.path.parent / f".state.json.{pid}-1.tmp").write_text("half")
        state.write(self.path, {"schema_version": 1, "n": 2})
        self.assertEqual(sorted(path.name for path in self.path.parent.iterdir()),
                         [f".state.json.{os.getppid()}-1.tmp", "state.json"])

    def test_writers_do_not_share_a_temporary_file(self):
        """One writer stops between writing its file and renaming it, and another writes all of its own meanwhile."""
        fsync, inside = os.fsync, []

        def slow(fd):
            fsync(fd)
            if not inside:
                inside.append(True)
                other = threading.Thread(target=state.write, args=(self.path, {"schema_version": 1, "n": "x" * 9999}))
                other.start()
                other.join()
                self.assertEqual(len(state.read(self.path)["n"]), 9999)
        with patch.object(os, "fsync", slow):
            state.write(self.path, {"schema_version": 1, "n": 2})
        self.assertEqual(state.read(self.path)["n"], 2)

    def test_only_a_missing_file_is_no_state(self):
        for text in ("", "{", "[]", "{}", '{"schema_version": 2}'):
            self.path.write_text(text)
            with self.assertRaises(Failure):
                state.read(self.path)
        self.path.unlink()
        self.assertIsNone(state.read(self.path))

    def test_an_operation_is_active_only_while_its_own_process_runs(self):
        pid = os.getppid()  # this process's own operations need no claim, so it takes another that runs
        owner = {**state.owner(), "pid": pid, "started": state._started(pid)}
        self.assertTrue(state.is_active({"owner": owner}))
        for changed in ({"started": owner["started"] - 1}, {"boot_id": "an earlier boot"}, {"pid": None}):
            self.assertFalse(state.is_active({"owner": owner | changed}), "a PID used again, or before a reboot")
        self.assertFalse(state.is_active({}))
