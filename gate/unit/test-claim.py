"""Two racks and one instance: only one gets it, whatever each had read before."""
import json
import shutil
import threading
from unittest.mock import patch

from labrack import Failure, backups, containers, engines, place, recovery, state
from unit import guest
from unit.guest import kill


class Claim(guest.GuestCase):
    def ready(self):
        self.install("v1.0.0")
        self.guest.send("before")

    def refuses(self, function, *args, **options):
        with self.assertRaisesRegex(Failure, "another rack changed it in the meantime"):
            function(*args, **options)

    def test_only_one_of_two_that_read_the_same_state_begins(self):
        self.ready()
        first, second = self.guest.instance(), self.guest.instance()
        first.begin("update", "preflight")
        claimed = self.guest.state()
        recovery.settle(second)
        self.refuses(second.begin, "remove", "applying", purge=True)
        self.assertEqual(self.guest.state(), claimed)
        first.stage("backing_up")
        self.assertEqual(self.guest.operation()["stage"], "backing_up")
        first.finish()
        self.assertNotIn("pending_operation", self.guest.state())

    def test_commands_that_overlap(self):
        """Each command reads the state, and then another one runs in between: to its end, or still under way."""
        self.ready()
        other = self.root / "other.tar.zst"
        self.ok(self.guest.rack("backup", "--output", other))
        for command in (["remove", "--purge-data"], ["remove"], ["update", "--app-only"], ["install"], ["backup"],
                        ["restore", other]):
            with self.subTest(command):
                early, running = self.guest.instance(), self.guest.instance()
                running.begin("backup", "backing_up", part=str(self.root / "x.part"), stopped=[])
                found, before = self.guest.state(), self.guest.containers()
                self.refuses(self.command, *command, inst=early)
                self.assertEqual((self.guest.state(), self.guest.containers()), (found, before))
                running.finish()
                self.serves("v1.0.0", "before")
        early = self.guest.instance()
        self.ok(self.guest.rack("install"))
        self.ok(self.guest.rack("remove"))
        self.refuses(self.command, "remove", "--purge-data", inst=early)
        self.assertTrue((self.guest.dir() / "data/mail/mailpit.db").exists())
        early = self.guest.instance()
        self.ok(self.guest.rack("remove", "--purge-data"))
        self.refuses(early.begin, "install", "applying")
        self.assertFalse(self.guest.dir().exists())

    def test_a_backup_overlaps_one_that_has_stopped_the_app(self):
        """The first ends between the second's checks and its claim, and leaves state.json as the second had read it."""
        self.ready()
        [container] = self.guest.containers()
        write, output, found = backups.write_bundle, self.root / "mine.tar.zst", self.guest.state()
        for flags in ([], ["--stop"]):
            for first_fails in (False, True):
                for second_fails in (False, True):
                    with self.subTest(flags, first_fails=first_fails, second_fails=second_fails):
                        first, second, seen = self.guest.instance(), self.guest.instance(), []
                        begin = second.begin
                        first.begin("backup", "backing_up", part=str(self.root / "x.part"), stopped=[container])
                        containers.stop(self.docker, first.project)

                        def claim(*args, first=first, begin=begin, first_fails=first_fails, **options):
                            if first_fails:
                                recovery.recover(first)
                            else:
                                containers.start(self.docker, [container])
                                first.finish()
                            self.assertEqual(self.guest.state(), found)
                            begin(*args, **options)

                        def written(*args, seen=seen, second_fails=second_fails, **options):
                            running = self.docker.running(args[0].project)
                            seen.append((options["live"], running, self.guest.operation().get("stopped") or []))
                            if second_fails:
                                raise Failure("forced")
                            return write(*args, **options)
                        with patch.object(second, "begin", claim), patch.object(backups, "write_bundle", written):
                            if second_fails:
                                with self.assertRaisesRegex(Failure, "forced; backup abandoned"):
                                    self.command("backup", "--output", output, *flags, inst=second)
                            else:
                                self.command("backup", "--output", output, *flags, inst=second)
                        self.assertEqual(seen, [(False, [], [container]) if flags else (True, [container], [])])
                        self.assertEqual(self.docker.running(first.project), [container])
                        self.serves("v1.0.0", "before")
                        self.assertEqual((self.guest.state(), output.exists()), (found, not second_fails))
                        output.unlink(missing_ok=True)

    def test_settings_that_change_before_a_backup_begins(self):
        """What the checks read, such as during a restore that is then undone, is read again under the claim."""
        guest.add_mount_app(self.guest.engine)
        one, two = self.root / "one", self.root / "two"
        for library in (one, two):
            library.mkdir()
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(one))
        self.ok(self.guest.rack("install", "--app", "notes"))
        output = self.root / "mine.tar.zst"
        for change, text in (({"library": str(two)}, "directories in settings.yml changed in the meantime"),
                             ({"library": 5}, "library must be a path")):
            with self.subTest(change):
                self.guest.settings(app="notes", library=str(one))
                inst = self.guest.instance(app="notes")
                begin = inst.begin

                def claim(*args, begin=begin, change=change, **options):
                    self.guest.settings(app="notes", **change)
                    begin(*args, **options)
                with patch.object(inst, "begin", claim), \
                        self.assertRaisesRegex(Failure, f"{text}.*backup abandoned"):
                    self.command("backup", "--include-mounts", "--output", output, inst=inst)
                self.assertFalse(output.exists())
                self.assertTrue(self.docker.running(inst.project))

    def test_only_one_recovers_an_interrupted_operation(self):
        """The second must not end the first one's children, which carry the same operation's ID."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.faults("^up", kill, "verifying")
        self.killed("update", "--app-only")
        one, two = self.guest.instance(), self.guest.instance()
        one.mark(owner=state.owner())
        with patch.object(state, "kill_orphans") as killing, patch.object(containers, "stop") as stop:
            self.refuses(recovery.recover, two)
        killing.assert_not_called()
        stop.assert_not_called()
        self.assertIn("rolled back", recovery.recover(one))
        self.serves("v1.0.0", "before")

    def test_the_end_of_one_operation_leaves_the_next_ones_files(self):
        """Another rack starts between the end of an operation and its cleanup, both after success and after failure."""
        self.ready()
        for end in ("finish", "give_up"):
            for failed in (False, True):
                with self.subTest(end, failed=failed):
                    first, second = self.guest.instance(), self.guest.instance()
                    first.begin("restore", "preflight")
                    done = [first.staging(), first.old()]
                    for path in done:
                        path.mkdir()
                    clean, needed = first.clean, []

                    def next_one(second=second, clean=clean, needed=needed, failed=failed):
                        second.__init__("mailpit", "default", second.engine, second.outside)
                        for _ in range(1 + failed):  # a failed recovery, and what is to replace it
                            second.begin("restore", "preflight")
                            for path in (second.staging(), second.old()):
                                path.mkdir()
                                (path / "file").touch()
                                needed.append(path)
                        clean()
                    with patch.object(first, "clean", next_one):
                        getattr(first, end)()
                    self.assertEqual([path.exists() for path in (*needed, *done)], [True] * len(needed) + [False] * 2)
                    while second.operation:
                        second.give_up()
                    self.leaves_nothing_behind()

    def test_nobody_claims_an_instance_while_it_is_cleaned(self):
        self.ready()
        first, second = self.guest.instance(), self.guest.instance()
        first.begin("restore", "preflight")
        first.old().mkdir()
        remove, claims = place.remove, []

        def claim():
            second.__init__("mailpit", "default", second.engine, second.outside)
            second.begin("restore", "preflight")

        def slow(path):
            claims.append(threading.Thread(target=claim))
            claims[0].start()
            claims[0].join(0.5)
            self.assertTrue(claims[0].is_alive())
            remove(path)
        with patch.object(place, "remove", slow):
            first.finish()
        [claimed] = claims
        claimed.join()
        self.assertEqual(self.guest.operation()["id"], second.operation["id"])
        second.finish()
        self.leaves_nothing_behind()

    def during_prune(self, act):
        """Prune, with act() in another thread from the moment every state.json has been read. It has to wait."""
        read, threads = state.read, []

        def read_then_act(path):
            found = read(path)
            if threading.current_thread() is threading.main_thread() and not threads:
                threads.append(threading.Thread(target=act))
                threads[0].start()
                threads[0].join(1)
            return found
        with patch.object(state, "read", read_then_act):
            engines.prune()
        threads[0].join()

    def test_pruning_keeps_the_engine_an_update_has_just_chosen(self):
        self.ready()
        self.guest.settings("two")
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", "two"))
        two = self.guest.instance("two")
        engine = self.guest.engine.with_name("v0.2.0")

        def update():
            two.begin("update", "preflight")
            two.mark(target={"engine_release": engine.name})
            guest.copy_engine(engine)
        shutil.copytree(self.guest.engine, engine.with_name("v0.0.9"))
        self.during_prune(update)
        self.assertEqual(two.operation["target"]["engine_release"], engine.name)
        self.assertTrue((engine / "bin/rack-engine").exists())
        self.assertFalse(engine.with_name("v0.0.9").exists())
        two.finish()
        engines.prune()
        self.assertEqual([path.name for path in engine.parent.iterdir()], [self.guest.engine.name])

    def test_an_install_does_not_begin_with_an_engine_that_is_gone(self):
        """The first instance has moved on to a new engine, and removes the one that a new instance's install runs."""
        self.ready()
        first, two, errors = self.guest.instance(), self.guest.instance("two"), []
        guest.copy_engine(self.guest.engine.with_name("v0.2.0"))
        first.save({**first.state, "engine_release": "v0.2.0"})

        def install():
            try:
                two.begin("install", "applying")
            except Failure as error:
                errors.append(str(error))
        self.during_prune(install)
        self.assertFalse(self.guest.engine.exists())
        self.assertEqual(len(errors), 1)
        self.assertIn("engine v0.1.0 is no longer installed", errors[0])
        self.assertFalse(two.dir.exists())

    def test_pruning_that_was_cut_off_leaves_no_half_engine(self):
        self.ready()
        old = self.guest.engine.with_name("v0.0.9")
        guest.copy_engine(old)
        with patch.object(shutil, "rmtree", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            engines.prune()
        self.assertFalse(old.exists())
        engines.prune()
        self.assertEqual(list(old.parent.iterdir()), [self.guest.engine])

    def test_two_first_installs(self):
        self.guest.publish("v1.0.0")
        first, second = self.guest.instance(), self.guest.instance()
        first.begin("install", "applying")
        self.refuses(second.begin, "restore", "preflight")
        self.assertEqual(json.loads((self.guest.dir() / "state.json").read_text())["pending_operation"]["kind"],
                         "install")
