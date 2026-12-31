#!/usr/bin/env python3
"""Two racks and one instance: only one gets it, whatever each had read before."""
import json
import os
import signal
import subprocess
import sys
import threading
import unittest.mock

import harness


class Claim(harness.GuestCase):
    def ready(self):
        self.install("v1.0.0")
        self.guest.send("before")
        self.engine_ = self.engine()

    def instance(self):
        return self.engine_.Instance("mailpit", "default")

    def refuses(self, function, *args, **options):
        with self.assertRaisesRegex(self.engine_.Failure, "another rack changed it in the meantime"):
            function(*args, **options)

    def test_only_one_of_two_that_read_the_same_state_begins(self):
        self.ready()
        first, second = self.instance(), self.instance()
        first.begin("update", "preflight")
        claimed = self.guest.state()
        self.engine_.settle(second)
        self.refuses(second.begin, "remove", "applying", purge=True)
        self.assertEqual(self.guest.state(), claimed)
        first.stage("backing_up")
        self.assertEqual(self.guest.operation()["stage"], "backing_up")
        first.finish()
        self.assertNotIn("pending_operation", self.guest.state())

    def test_commands_that_overlap(self):
        """Each command reads the state, and then another one runs in between: to its end, or still under way."""
        self.ready()
        other = self.guest.root / "other.tar.zst"
        self.ok(self.guest.rack("backup", "--output", other))
        for command in (["remove", "--purge-data"], ["remove"], ["update", "--app-only"], ["install"], ["backup"],
                        ["restore", other]):
            with self.subTest(command):
                early, running = self.instance(), self.instance()
                running.begin("backup", "backing_up", part=str(self.guest.root / "x.part"), stopped=[])
                state, containers = self.guest.state(), self.guest.containers()
                self.refuses(self.command, self.engine_, *command, inst=early)
                self.assertEqual((self.guest.state(), self.guest.containers()), (state, containers))
                running.finish()
                self.serves("v1.0.0", "before")
        early = self.instance()
        self.ok(self.guest.rack("install"))
        self.ok(self.guest.rack("remove"))
        self.refuses(self.command, self.engine_, "remove", "--purge-data", inst=early)
        self.assertTrue((self.guest.dir() / "data/mail/mailpit.db").exists())
        early = self.instance()
        self.ok(self.guest.rack("remove", "--purge-data"))
        self.refuses(early.begin, "install", "applying")
        self.assertFalse(self.guest.dir().exists())

    def test_real_processes_race(self):
        """Eight processes read the same state, wait for each other, and begin at once. Again and again."""
        self.ready()
        code = """
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("rack_engine", sys.argv[1])
engine = importlib.util.module_from_spec(importlib.util.spec_from_loader("rack_engine", loader))
loader.exec_module(engine)
for line in sys.stdin:
    if line == "read\\n":
        inst = engine.Instance("mailpit", "default")
        print("ready", flush=True)
    elif line == "begin\\n":
        try:
            inst.begin("remove", "applying", purge=True)
            print(inst.operation["id"], flush=True)
        except engine.Failure as error:
            print("refused" if "another rack" in str(error) else error, flush=True)
    else:
        inst.finish()
        print("done", flush=True)
"""
        racks = [subprocess.Popen([sys.executable, "-B", "-c", code, self.guest.engine / "bin/rack-engine"], text=True,
                                  env=self.guest.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(8)]
        for rack in racks:
            self.addCleanup(rack.communicate)

        def tell(who, line):
            for rack in who:
                rack.stdin.write(line + "\n")
                rack.stdin.flush()
            return [rack.stdout.readline().strip() for rack in who]
        for _ in range(20):
            self.assertEqual(set(tell(racks, "read")), {"ready"})
            answers = tell(racks, "begin")
            [winner] = [i for i, answer in enumerate(answers) if answer != "refused"]
            self.assertEqual(self.guest.operation()["id"], answers[winner])
            self.assertEqual(tell([racks[winner]], "finish"), ["done"])
        self.leaves_nothing_behind()

    def test_only_one_recovers_an_interrupted_operation(self):
        """The second must not end the first one's children, which carry the same operation's ID."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.guest.set("faults", [{"match": " up ", "do": "hang", "stage": "verifying"}])
        run = self.guest.start("update", "--app-only")
        self.wait_for(lambda: self.guest.operation().get("stage") == "verifying", "the update to reach verifying")
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        self.guest.set("faults", [])
        one, two = self.instance(), self.instance()
        one.mark(owner=self.engine_.state.owner())
        child = subprocess.Popen(["sleep", "60"], env={**os.environ, "LABRACK_OPERATION": one.operation["id"]})
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        with unittest.mock.patch.object(self.engine_.containers, "stop") as stop:
            self.refuses(self.engine_.recover, two)
        stop.assert_not_called()
        self.assertIsNone(child.poll())
        self.assertIn("rolled back", self.engine_.recover(one))
        self.serves("v1.0.0", "before")

    def test_the_end_of_one_operation_leaves_the_next_ones_files(self):
        """Another rack starts between the end of an operation and its cleanup, both after success and after failure."""
        self.ready()
        for end in ("finish", "give_up"):
            for failed in (False, True):
                with self.subTest(end, failed=failed):
                    first, second = self.instance(), self.instance()
                    first.begin("restore", "preflight")
                    done = [first.staging(), first.old()]
                    for path in done:
                        path.mkdir()
                    clean, needed = first.clean, []

                    def next_one(second=second, clean=clean, needed=needed, failed=failed):
                        second.__init__("mailpit", "default")
                        for _ in range(1 + failed):  # a failed recovery, and what is to replace it
                            second.begin("restore", "preflight")
                            for path in (second.staging(), second.old()):
                                path.mkdir()
                                (path / "file").touch()
                                needed.append(path)
                        clean()
                    with unittest.mock.patch.object(first, "clean", next_one):
                        getattr(first, end)()
                    self.assertEqual([path.exists() for path in (*needed, *done)], [True] * len(needed) + [False] * 2)
                    while second.operation:
                        second.give_up()
                    self.leaves_nothing_behind()

    def test_nobody_claims_an_instance_while_it_is_cleaned(self):
        self.ready()
        first, second = self.instance(), self.instance()
        first.begin("restore", "preflight")
        first.old().mkdir()
        remove, claims = self.engine_.place.remove, []

        def claim():
            second.__init__("mailpit", "default")
            second.begin("restore", "preflight")

        def slow(path):
            claims.append(threading.Thread(target=claim))
            claims[0].start()
            claims[0].join(0.5)
            self.assertTrue(claims[0].is_alive())
            remove(path)
        with unittest.mock.patch.object(self.engine_.place, "remove", slow):
            first.finish()
        [claimed] = claims
        claimed.join()
        self.assertEqual(self.guest.operation()["id"], second.operation["id"])
        second.finish()
        self.leaves_nothing_behind()

    def test_two_first_installs(self):
        self.guest.publish("v1.0.0")
        self.engine_ = self.engine()
        first, second = self.instance(), self.instance()
        first.begin("install", "applying")
        self.refuses(second.begin, "restore", "preflight")
        self.assertEqual(json.loads((self.guest.dir() / "state.json").read_text())["pending_operation"]["kind"],
                         "install")


if __name__ == "__main__":
    harness.main()
