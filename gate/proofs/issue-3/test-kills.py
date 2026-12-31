"""SIGKILL in the middle of every stage of an update and a restore, with the real Ansible: `rack recover` ends each.

It also leaves what a kill does in reality and a unit test can't: an ansible-playbook that goes on without its rack.
"""
import re
import signal
import unittest

from integration import harness

STAGES = {"preflight": "^pull", "backing_up": "^stop", "applying": " up .*--no-start", "verifying": " up ",
          "committed": " up "}


class Kills(unittest.TestCase):
    def setUp(self):
        self.guest = harness.Guest()
        self.addCleanup(self.guest.close)
        self.guest.publish("v1.0.0")
        self.guest.settings()
        self.ok(self.guest.rack("install"))
        self.guest.send("before")
        self.guest.publish("v2.0.0", "v1.0.0")

    def ok(self, done):
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def kill(self, stage, *command):
        self.guest.set("faults", [{"match": STAGES[stage], "do": "hang", "stage": stage}])
        calls = len(self.guest.calls())
        run = self.guest.start(*command)
        harness.wait_for(lambda: self.guest.operation().get("stage") == stage
                         and re.search(STAGES[stage], self.guest.calls()[calls:], re.M), f"{command[0]} in {stage}")
        self.assertIn("is running", self.guest.rack("backup").stderr)
        run.send_signal(signal.SIGKILL)
        run.wait()
        self.guest.set("faults", [])
        self.guest.run("docker", "fake-reboot")
        self.assertIn(f"{command[0]} was interrupted during {stage}", self.ok(self.guest.rack("recover")))

    def serves(self, version, *messages):
        harness.wait_for(self.guest.app, "the app to answer", 10)
        self.assertEqual((self.guest.app()["version"], self.guest.app()["messages"]), (version, list(messages)))
        self.assertEqual(self.guest.state()["app_version"], version)
        self.assertNotIn("pending_operation", self.guest.state())

    def test_an_update(self):
        for stage in STAGES:
            with self.subTest(stage):
                self.kill(stage, "update", "--app-only")
                self.serves("v2.0.0" if stage == "committed" else "v1.0.0", "before")

    def test_a_restore(self):
        bundle = self.guest.root / "old.tar.zst"
        self.ok(self.guest.rack("backup", "default", "--output", bundle))
        self.ok(self.guest.rack("update", "default", "--app-only"))
        self.guest.send("after")
        for stage in ("preflight", "backing_up", "applying", "verifying"):
            with self.subTest(stage):
                self.kill(stage, "restore", bundle)
                self.serves("v2.0.0", "before", "after")
