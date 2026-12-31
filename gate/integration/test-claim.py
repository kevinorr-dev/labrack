#!/usr/bin/env python3
"""Two racks and one instance: only one gets it, whatever each had read before."""
import json
import os
import shutil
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

    def test_a_backup_overlaps_one_that_has_stopped_the_app(self):
        """The first ends between the second's checks and its claim, and leaves state.json as the second had read it."""
        self.ready()
        engine, [container] = self.engine_, self.guest.containers()
        write, output, patch = engine.write_bundle, self.guest.root / "mine.tar.zst", unittest.mock.patch.object
        state = self.guest.state()
        for flags in ([], ["--stop"]):
            for first_fails in (False, True):
                for second_fails in (False, True):
                    with self.subTest(flags, first_fails=first_fails, second_fails=second_fails):
                        first, second, seen = self.instance(), self.instance(), []
                        begin = second.begin
                        first.begin("backup", "backing_up", part=str(self.guest.root / "x.part"), stopped=[container])
                        engine.containers.stop(first.project)

                        def claim(*args, first=first, begin=begin, first_fails=first_fails, **options):
                            if first_fails:
                                engine.recover(first)
                            else:
                                engine.containers.start([container])
                                first.finish()
                            self.assertEqual(self.guest.state(), state)
                            begin(*args, **options)

                        def written(*args, seen=seen, second_fails=second_fails, **options):
                            running = engine.containers.running(args[0].project)
                            seen.append((options["live"], running, self.guest.operation().get("stopped") or []))
                            if second_fails:
                                raise engine.Failure("forced")
                            return write(*args, **options)
                        with patch(second, "begin", claim), patch(engine, "write_bundle", written):
                            if second_fails:
                                with self.assertRaisesRegex(engine.Failure, "forced; backup abandoned"):
                                    self.command(engine, "backup", "--output", output, *flags, inst=second)
                            else:
                                self.command(engine, "backup", "--output", output, *flags, inst=second)
                        self.assertEqual(seen, [(False, [], [container]) if flags else (True, [container], [])])
                        self.assertEqual(engine.containers.running(first.project), [container])
                        self.serves("v1.0.0", "before")
                        self.assertEqual((self.guest.state(), output.exists()), (state, not second_fails))
                        output.unlink(missing_ok=True)

    def test_settings_that_change_before_a_backup_begins(self):
        """What the checks read, such as during a restore that is then undone, is read again under the claim."""
        harness.add_mount_app(self.guest.engine)
        one, two = self.guest.root / "one", self.guest.root / "two"
        for library in (one, two):
            library.mkdir()
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(one))
        self.ok(self.guest.rack("install", "--app", "notes"))
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        for change, text in (({"library": str(two)}, "directories in settings.yml changed in the meantime"),
                             ({"library": 5}, "library must be a path")):
            with self.subTest(change):
                self.guest.settings(app="notes", library=str(one))
                inst = engine.Instance("notes", "default")
                begin = inst.begin

                def claim(*args, begin=begin, change=change, **options):
                    self.guest.settings(app="notes", **change)
                    begin(*args, **options)
                with unittest.mock.patch.object(inst, "begin", claim), \
                        self.assertRaisesRegex(engine.Failure, f"{text}.*backup abandoned"):
                    self.command(engine, "backup", "--include-mounts", "--output", output, inst=inst)
                self.assertFalse(output.exists())
                self.assertTrue(engine.containers.running(inst.project))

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

    def during_prune(self, act):
        """Prune, with act() in another thread from the moment every state.json has been read. It has to wait."""
        engines, threads = self.engine_.engines, []
        read = engines.state.read

        def read_then_act(path):
            found = read(path)
            if threading.current_thread() is threading.main_thread() and not threads:
                threads.append(threading.Thread(target=act))
                threads[0].start()
                threads[0].join(1)
            return found
        with unittest.mock.patch.object(engines.state, "read", read_then_act):
            engines.prune()
        threads[0].join()

    def test_pruning_keeps_the_engine_an_update_has_just_chosen(self):
        self.ready()
        self.guest.settings("two")
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", "two"))
        two = self.engine_.Instance("mailpit", "two")
        engine = self.guest.engine.with_name("v0.2.0")

        def update():
            two.begin("update", "preflight")
            two.mark(target={"engine_release": engine.name})
            harness.copy_engine(engine)
        shutil.copytree(self.guest.engine, engine.with_name("v0.0.9"))
        self.during_prune(update)
        self.assertEqual(two.operation["target"]["engine_release"], engine.name)
        self.assertTrue((engine / "bin/rack-engine").exists())
        self.assertFalse(engine.with_name("v0.0.9").exists())
        two.finish()
        self.engine_.engines.prune()
        self.assertEqual([path.name for path in engine.parent.iterdir()], [self.guest.engine.name])

    def test_an_install_does_not_begin_with_an_engine_that_is_gone(self):
        """The first instance has moved on to a new engine, and removes the one that a new instance's install runs."""
        self.ready()
        first, two, errors = self.instance(), self.engine_.Instance("mailpit", "two"), []
        harness.copy_engine(self.guest.engine.with_name("v0.2.0"))
        first.save({**first.state, "engine_release": "v0.2.0"})

        def install():
            try:
                two.begin("install", "applying")
            except self.engine_.Failure as error:
                errors.append(str(error))
        self.during_prune(install)
        self.assertFalse(self.guest.engine.exists())
        self.assertEqual(len(errors), 1)
        self.assertIn("engine v0.1.0 is no longer installed", errors[0])
        self.assertFalse(two.dir.exists())

    def test_pruning_that_was_cut_off_leaves_no_half_engine(self):
        self.ready()
        engines, old = self.engine_.engines, self.guest.engine.with_name("v0.0.9")
        harness.copy_engine(old)
        with unittest.mock.patch.object(engines.shutil, "rmtree", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            engines.prune()
        self.assertFalse(old.exists())
        engines.prune()
        self.assertEqual(list(old.parent.iterdir()), [self.guest.engine])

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
