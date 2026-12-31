#!/usr/bin/env python3
"""`rack backup` and `rack remove`: what a bundle holds, what a failure leaves, and what a removal keeps."""
import contextlib
import errno
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import harness

CONTAINER = "labrack-mailpit-default-mailpit-1"


def no_links(*_, **__):
    raise PermissionError(errno.EPERM, "forced: no hard links on this filesystem")


class Killed(BaseException):
    """Ends rack as a kill would: nothing in it tidies up."""


class Backup(harness.GuestCase):
    def ready(self, **options):
        self.install("v1.0.0", **options)
        self.guest.send("before")

    def pid(self):
        return self.guest.containers()[CONTAINER]["pid"]

    def parts(self, output):
        return [path for path in output.parent.iterdir() if path.name.endswith(".part")]

    def subjects(self, bundle):
        """The messages in a bundle's database, which has to be sound."""
        copy = Path(tempfile.mkdtemp(dir=self.guest.root))
        for name, content in harness.unbundled(bundle).items():
            if name.startswith("data/mail/"):
                (copy / Path(name).name).write_bytes(content)
        with sqlite3.connect(copy / "mailpit.db") as database:
            self.assertEqual(database.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return [row[0] for row in database.execute("SELECT subject FROM messages")]

    def test_a_live_backup(self):
        self.ready(secrets={"ui_auth": harness.PASSWORD}, label="mine")
        pid = self.pid()
        done = self.ok(self.guest.rack("backup"))
        self.assertEqual(self.pid(), pid, "the app was restarted")
        [bundle] = self.guest.bundles()
        self.assertIn(str(bundle), done)
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        self.assertRegex(bundle.name, r"^manual-mailpit-default-\d{8}T\d{12}Z\.tar\.zst$")
        held = harness.unbundled(bundle)
        self.assertEqual(sorted(held), ["bundle.json", "data", "data/mail", "data/mail/mailpit.db", "secrets.yml",
                                        "settings.yml"])
        self.assertEqual(json.loads(held["secrets.yml"]), {"ui_auth": harness.PASSWORD})
        self.assertEqual(json.loads(held["settings.yml"])["label"], "mine")
        meta, state = json.loads(held["bundle.json"]), self.guest.state()
        self.assertEqual({key: meta[key] for key in ("bundle_schema", "app", "source_origin", "app_version",
                                                     "artifacts", "engine_release")},
                         {"bundle_schema": 1, "app": "mailpit", "source_origin": "https://github.com/axllent/mailpit",
                          "app_version": "v1.0.0", "artifacts": state["artifacts"], "engine_release": "v0.1.0"})
        self.assertRegex(meta["created_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual({name: entry["sha256"] for name, entry in meta["entries"].items() if "sha256" in entry},
                         {name: harness.hashlib.sha256(content).hexdigest() for name, content in held.items()
                          if content is not None and name != "bundle.json"})
        self.assertEqual(self.subjects(bundle), ["before"])
        self.assertIsNone(state.get("pending_operation"))
        self.leaves_nothing_behind()

    def test_output_stop_and_check(self):
        self.ready()
        calls, before = self.guest.calls(), self.guest.state()
        self.assertIn("v1.0.0", self.ok(self.guest.rack("backup", "--check")))
        self.assertEqual((self.guest.bundles(), self.guest.state()), ([], before))
        self.assertNotIn("stop", self.guest.calls()[len(calls):])
        directory = self.guest.root / "it's $HOME {{ 7 * 7 }}, ok"
        directory.mkdir()
        self.ok(self.guest.rack("backup", "--output", directory, "--stop"))
        [bundle] = directory.iterdir()
        self.assertEqual((bundle.stat().st_mode & 0o777, self.subjects(bundle)), (0o600, ["before"]))
        self.assertIn("stop", self.guest.calls()[len(calls):])
        self.serves("v1.0.0", "before")
        self.fails(self.guest.rack("backup", "--output", bundle), "exists already")
        self.fails(self.guest.rack("backup", "--output", directory / "no/where.tar.zst"), "is not a directory")
        self.fails(self.guest.rack("backup", "--output", self.guest.dir() / "data/inside.tar.zst"), "inside the data")
        self.ok(self.guest.rack("backup", "--output", "named.tar.zst", cwd=directory))
        self.assertEqual(self.subjects(directory / "named.tar.zst"), ["before"])

    def test_an_app_that_was_stopped_stays_stopped(self):
        self.ready()
        self.guest.run("docker", "stop", CONTAINER)
        self.ok(self.guest.rack("backup", "--stop"))
        self.assertIsNone(self.guest.app())
        self.assertEqual(self.subjects(self.guest.bundles()[0]), ["before"])

    def test_a_failure_leaves_no_file_and_the_app_running(self):
        self.ready()
        output = self.guest.root / "mine.tar.zst"
        (self.guest.docker / "zstd-fail").touch()
        for flags in ([], ["--stop"], ["--stop", "--output", output]):
            self.fails(self.guest.rack("backup", *flags), "backup failed during backing_up", "forced zstd failure")
            self.assertEqual((self.guest.bundles(), output.exists(), self.parts(output)),
                             ([], False, []))
            self.serves("v1.0.0", "before")
            self.settled("v1.0.0")

    def test_a_failure_after_the_bundle_has_its_name(self):
        """Every step from the rename to the end of the operation fails once, by an error and by a kill."""
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        real = {name: getattr(engine.state, name) for name in ("sync_dir", "write")}

        def failing(name, error):
            """Fail that function's next call once the bundle is published, before it acts or, for write, after."""
            def fails(*args):
                if not output.exists() or done:
                    return real[name.partition("-")[0]](*args)
                done.append(name)
                if name == "write-late":
                    real["write"](*args)
                raise error
            return fails
        for name in ("sync_dir", "write", "write-late"):
            for error in (OSError("forced"), Killed()):
                with self.subTest(name, error=error):
                    done = []
                    with harness.unittest.mock.patch.object(engine.state, name.partition("-")[0], failing(name, error)):
                        with self.assertRaises((engine.Failure, Killed)) as caught:
                            self.command(engine, "backup", "--output", output)
                    self.assertEqual(done, [name])
                    ended = name == "write-late" and isinstance(error, Killed)  # it had reached the disk
                    if isinstance(error, Killed) and not ended:
                        self.assertTrue(output.exists())
                        self.command(engine, "recover")
                    elif not ended:
                        self.assertIn("backup abandoned", str(caught.exception))
                    self.assertEqual(output.exists(), ended)
                    self.assertNotIn("pending_operation", self.guest.state())
                    output.unlink(missing_ok=True)
                    self.command(engine, "backup", "--output", output)  # the same one can be tried again
                    self.assertEqual(self.subjects(output), ["before"])
                    output.unlink()
        self.serves("v1.0.0", "before")

    def test_a_file_that_is_not_ours_stays(self):
        """Something else takes the name while the bundle is written: it is neither replaced nor removed."""
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        write = engine.write_bundle

        def slow(*args, **options):
            made = write(*args, **options)
            output.write_text("someone else's")
            return made
        with harness.unittest.mock.patch.object(engine, "write_bundle", slow), \
                self.assertRaisesRegex(engine.Failure, "exists already; backup abandoned"):
            self.command(engine, "backup", "--output", output)
        self.assertEqual(output.read_text(), "someone else's")
        self.settled("v1.0.0")

    def test_a_copy_of_our_bundle_that_is_not_ours_stays(self):
        """Another writer's file has the very bytes and time of our own, and still is not ours to remove."""
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        publish, patch = engine.place.publish, harness.unittest.mock.patch.object

        def taken(source, target):
            """It has the name first."""
            shutil.copy2(source, target)
            theirs.append(engine.place.identity(target))
            publish(source, target)

        def taken_and_killed_before(source, target):
            shutil.copy2(source, target)
            theirs.append(engine.place.identity(target))
            raise Killed

        def taken_and_killed_after(source, target):
            with self.assertRaises(FileExistsError):
                taken(source, target)
            raise Killed

        def replaced(source, target):
            """We have the name first, and then it is replaced."""
            shutil.copy2(source, f"{target}.new")
            publish(source, target)
            os.replace(f"{target}.new", target)
            theirs.append(engine.place.identity(target))
            raise OSError("forced")
        for act in (taken, taken_and_killed_before, taken_and_killed_after, replaced):
            for links in (True, False):
                for cut_off in (False, True):  # recovery itself, after it has dealt with the files
                    with self.subTest(act.__name__, links=links, cut_off=cut_off):
                        theirs = []
                        after_files = patch(engine.Instance, "give_up", side_effect=Killed) if cut_off \
                            else contextlib.nullcontext()
                        with patch(engine.place, "publish", act), after_files, \
                                patch(engine.os, "link", os.link if links else no_links), \
                                self.assertRaises((engine.Failure, Killed)):
                            self.command(engine, "backup", "--output", output)
                        if cut_off:
                            with after_files, self.assertRaises(Killed):
                                self.command(engine, "recover")
                        if self.guest.operation():
                            self.command(engine, "recover")
                        self.assertEqual([engine.place.identity(output)], theirs)
                        self.assertEqual((self.subjects(output), self.parts(output)), (["before"], []))
                        self.assertNotIn("pending_operation", self.guest.state())
                        output.unlink()
        self.settled("v1.0.0")

    def test_killed_while_the_bundle_gets_its_name(self):
        """Between the two names, and right after: it is our own file, and goes."""
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        publish, patch = engine.place.publish, harness.unittest.mock.patch.object

        def killed_after(source, target):
            publish(source, target)
            raise Killed

        def kept(path, *args, **options):
            if str(path).endswith(".part"):
                raise Killed
            unlink(path, *args, **options)
        unlink = os.unlink
        for name, links, parts, patched in (
                ("two names", True, 1, patch(engine.os, "unlink", kept)),
                ("linked", True, 0, patch(engine.place, "publish", killed_after)),
                ("renamed", False, 0, patch(engine.place, "publish", killed_after))):
            with self.subTest(name):
                with patched, patch(engine.os, "link", os.link if links else no_links), self.assertRaises(Killed):
                    self.command(engine, "backup", "--output", output)
                self.assertEqual((output.exists(), len(self.parts(output))), (True, parts))
                self.command(engine, "recover")
                self.assertEqual((output.exists(), self.parts(output)), (False, []))
        self.settled("v1.0.0")

    def test_a_place_that_rack_cleans_up_is_refused(self):
        """Anything of Labrack's but the instance's own backups/, where only the automatic names are taken."""
        self.ready()
        two = self.guest.dir("two")
        (two / "backups").mkdir(parents=True)
        (self.guest.root / "link").symlink_to(self.guest.dir())
        before = self.guest.tree()
        number = "0123456789abcdef"
        for path in (self.guest.dir() / f".staging-{number}", self.guest.dir() / f".old-{number}",
                     self.guest.dir() / ".state.json.1-1.tmp", self.guest.dir() / "mine.tar.zst",
                     self.guest.root / f"link/.staging-{number}", self.guest.dir() / f"backups/../.old-{number}",
                     two / f".old-{number}", two / "backups/pre-update-20190101T000000000000Z.tar.zst", two,
                     self.guest.engine.parent / "mine", self.guest.opt / "runtime/mine",
                     self.guest.root / "var/log/labrack/mailpit/default/0.log"):
            for flags in ([], ["--check"]):
                with self.subTest(path, flags=flags):
                    self.fails(self.guest.rack("backup", "--app", "mailpit", "--output", path, *flags),
                               "which rack manages")
                    self.assertEqual(self.guest.tree().keys(), before.keys())
        for name in (f".staging-{number}", f".old-{number}"):  # outside, and in backups/, nothing takes these names
            for path in (self.guest.root / name, self.guest.dir() / "backups" / name):
                self.ok(self.guest.rack("backup", "--output", path))
                self.assertEqual(self.subjects(path), ["before"])

    def two(self):
        """A second instance, whose bundles hold the message `two`."""
        self.guest.settings("two")
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", "two"))
        self.wait_for(lambda: self.guest.app("two"), "the second app to answer")
        self.guest.send("two", "two")

    def test_two_instances_that_share_an_output(self):
        """The second one's whole backup runs at each point of the first one's where another writer could show."""
        self.ready()
        self.two()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        real = {"write_bundle": engine.write_bundle, "mark": engine.Instance.mark}

        def second():
            self.ok(self.guest.rack("backup", "--app", "mailpit", "--instance", "two", "--output", output))

        def early(*args, **options):
            second()
            return real["write_bundle"](*args, **options)

        def late(inst, *args, **options):  # its name is recorded, and not taken yet
            real["mark"](inst, *args, **options)
            if "published" in options:
                self.assertEqual(len(self.parts(output)), 1)
                second()
        for name, patch in (("early", harness.unittest.mock.patch.object(engine, "write_bundle", early)),
                            ("late", harness.unittest.mock.patch.object(engine.Instance, "mark", late))):
            for links in (True, False):
                with self.subTest(name, links=links), patch, harness.unittest.mock.patch.object(
                        engine.os, "link", engine.os.link if links else no_links):
                    with self.assertRaisesRegex(engine.Failure, "exists already; backup abandoned"):
                        self.command(engine, "backup", "--output", output)
                self.assertEqual((self.subjects(output), self.parts(output)), (["two"], []))
                output.unlink()
        with harness.unittest.mock.patch.object(engine.os, "link", no_links):
            self.command(engine, "backup", "--output", output)
        self.assertEqual((self.subjects(output), self.parts(output)), (["before"], []))

    def test_another_writers_part_file_stays(self):
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        write, theirs = engine.write_bundle, output.with_name("mine.tar.zst.part")

        def meanwhile(*args, **options):
            theirs.write_text("someone else's")
            return write(*args, **options)
        with harness.unittest.mock.patch.object(engine, "write_bundle", meanwhile):
            self.command(engine, "backup", "--output", output)
        self.assertEqual((theirs.read_text(), self.subjects(output)), ("someone else's", ["before"]))

    def test_two_backups_race_for_an_output(self):
        self.ready()
        self.two()
        output = self.guest.root / "mine.tar.zst"
        for _ in range(3):
            command = [str(self.guest.shim), "backup", "--app", "mailpit", "--output", str(output), "--instance"]
            runs = [subprocess.Popen([*command, name], env=self.guest.env, stdout=subprocess.PIPE, text=True,
                                     stderr=subprocess.STDOUT) for name in ("default", "two")]
            outputs = [run.communicate()[0] for run in runs]
            self.assertEqual(sorted(run.returncode for run in runs), [0, 1], outputs)
            winner = [run.returncode for run in runs].index(0)
            self.assertIn("exists already", outputs[1 - winner])
            self.assertEqual((self.subjects(output), self.parts(output)), ([["before"], ["two"]][winner], []))
            output.unlink()

    def test_tidying_up_cannot_fail_a_backup(self):
        self.ready()
        engine, output = self.engine(), self.guest.root / "mine.tar.zst"
        with harness.unittest.mock.patch.object(engine.place, "remove", side_effect=OSError("forced")):
            (self.guest.dir() / f".old-{'0' * 16}").mkdir()
            self.command(engine, "backup", "--output", output)
        self.assertEqual(self.subjects(output), ["before"])
        self.ok(self.guest.rack("backup"))  # the next one takes what was left
        self.settled("v1.0.0")

    def test_an_app_that_was_never_installed_makes_no_bundle(self):
        """Its bundle would name no version, so no restore could take it. An app that was removed still has one."""
        self.guest.publish("v1.0.0")
        self.guest.settings()
        self.guest.set("broken", ["v1.0.0"])
        self.fails(self.guest.rack("install", "--app", "mailpit"), "its containers were removed")
        (self.guest.dir() / "data/mail/kept").write_text("mine")
        state, output = self.guest.state(), self.guest.root / "mine.tar.zst"
        for flags in ([], ["--check"], ["--output", output], ["--output", output, "--check"], ["--stop"]):
            self.fails(self.guest.rack("backup", *flags), "was never installed", "run `rack install`")
            self.assertEqual((self.guest.state(), self.guest.bundles(), output.exists()), (state, [], False))
        self.guest.set("broken", [])
        self.install("v1.0.0", "two")
        self.ok(self.guest.rack("backup", "--app", "mailpit", "--instance", "two", "--output", output))
        self.ok(self.guest.rack("remove", "--app", "mailpit", "--instance", "two", "--purge-data"))  # it has the ports
        self.ok(self.guest.rack("restore", output))  # it still saves the data that no manual backup would
        [saved] = self.guest.bundles("pre-restore-*")
        self.assertEqual(harness.unbundled(saved)["data/mail/kept"], b"mine")
        self.assertFalse((self.guest.dir() / "data/mail/kept").exists())
        self.ok(self.guest.rack("remove"))
        self.ok(self.guest.rack("backup", "--output", f"{output}.2"))
        self.ok(self.guest.rack("restore", f"{output}.2"))

    def test_settings_or_secrets_that_no_restore_takes(self):
        """They are refused before the app is touched, whether it runs, is stopped or was removed."""
        self.ready(secrets={"ui_auth": harness.PASSWORD})
        output = self.guest.root / "mine.tar.zst"
        self.ok(self.guest.rack("backup", "--output", output))
        good = {name: (self.guest.dir() / name).read_text() for name in ("settings.yml", "secrets.yml")}

        def refused():
            for name, value, text in (("secrets.yml", {"ui_auth": "no-colon"}, "secrets.yml: ui_auth must be"),
                                      ("secrets.yml", {"other": "x"}, "'other' is not a secret of Mailpit"),
                                      ("settings.yml", {"http_port": 0}, "settings.yml: http_port must be a port")):
                (self.guest.dir() / name).write_text(json.dumps(value))
                state, calls = self.guest.state(), self.guest.calls()
                for flags in ([], ["--stop"], ["--check"], ["--stop", "--check"]):
                    with self.subTest(value, flags=flags, status=state["status"]):
                        done = self.fails(self.guest.rack("backup", *flags), text)
                        self.assertNotIn("no-colon", done.stdout + done.stderr)
                        self.assertEqual((self.guest.state(), self.guest.bundles()), (state, []))
                        self.assertNotIn("stop", self.guest.calls()[len(calls):])
                (self.guest.dir() / name).write_text(good[name])
        refused()
        self.guest.run("docker", "stop", CONTAINER)
        refused()
        self.ok(self.guest.rack("remove"))
        refused()
        (self.guest.dir() / "secrets.yml").unlink()  # this is no secrets, which a restore takes
        self.ok(self.guest.rack("backup", "--check"))
        self.ok(self.guest.rack("backup", "--output", f"{output}.2"))
        (self.guest.dir() / "secrets.yml").write_text('{"ui_auth": "no-colon"}')
        self.ok(self.guest.rack("restore", f"{output}.2"))  # what it replaces is saved as it is
        [saved] = self.guest.bundles("pre-restore-*")
        self.assertEqual(json.loads(harness.unbundled(saved)["secrets.yml"]), {"ui_auth": "no-colon"})
        self.serves("v1.0.0", "before")

    def test_interrupted_while_the_app_is_stopped(self):
        self.ready()
        output = self.guest.root / "mine.tar.zst"
        (self.guest.docker / "zstd-hang").touch()
        run = self.guest.start("backup", "--stop", "--output", str(output))
        self.wait_for(lambda: self.parts(output), "the bundle to be started")
        self.assertIsNone(self.guest.app())
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        (self.guest.docker / "zstd-hang").unlink()
        self.assertIn("backup was interrupted", self.ok(self.guest.rack("recover")))
        self.assertEqual((output.exists(), self.parts(output)), (False, []))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def full_disk(self, engine, still_full):
        """state.write fails for want of space whenever still_full() says so."""
        write = engine.state.write

        def full(*args):
            if still_full():
                raise OSError(errno.ENOSPC, "forced: no space left on device")
            write(*args)
        return harness.unittest.mock.patch.object(engine.state, "write", full)

    def test_a_full_disk_while_the_app_is_stopped(self):
        """The unfinished bundle takes the last space. The app is started again, whether or not deleting it helps."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        engine, parts = self.engine(), []

        def filled(inst, *_, **__):
            self.assertEqual(engine.containers.running(inst.project), [])
            parts.append(Path(inst.operation["part"]))
            parts[-1].write_text("half")
            raise OSError(errno.ENOSPC, "forced: no space left on device")
        for command in (["backup", "--stop"], ["update", "--app-only"]):
            for sustained in (False, True):
                with self.subTest(command, sustained=sustained):
                    parts.clear()
                    with harness.unittest.mock.patch.object(engine, "write_bundle", filled), \
                            self.full_disk(engine, lambda sustained=sustained: parts and (
                                sustained or parts[0].exists())), \
                            self.assertRaisesRegex(engine.Failure, "recovery is not finished: .*no space left"
                                                   if sustained else "abandoned; the app is on v1.0.0"):
                        self.command(engine, *command)
                    self.assertFalse(parts[0].exists())
                    self.serves("v1.0.0", "before")
                    self.assertEqual(self.guest.operation().get("stage"), "backing_up" if sustained else None)
                    if sustained:
                        self.command(engine, "recover")
                    self.settled("v1.0.0")

    def test_a_full_disk_after_an_interruption(self):
        """Another rack claims the operation before it undoes it, and frees the space that this needs."""
        self.ready()
        (self.guest.docker / "zstd-hang").touch()
        run = self.guest.start("backup", "--stop")
        self.wait_for(lambda: self.guest.bundles("*.part") + self.guest.bundles(".*.part"), "the bundle to be started")
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        engine, before = self.engine(), self.guest.state()
        [part] = self.parts(self.guest.dir() / "backups/any")
        with self.full_disk(engine, lambda: True), harness.unittest.mock.patch.object(
                engine.containers, "start") as start, self.assertRaisesRegex(OSError, "no space left"):
            self.command(engine, "recover")
        start.assert_not_called()  # without the claim, another rack may be doing the same
        self.assertEqual((self.guest.state(), part.exists()), (before, False))
        part.write_text("half")
        with self.full_disk(engine, part.exists):
            self.command(engine, "recover")
        (self.guest.docker / "zstd-hang").unlink()
        self.assertFalse(part.exists())
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_full_disk_while_an_update_is_undone(self):
        """The prior version can't be put back for good, so the app is stopped, although that can't be recorded."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.guest.set("broken", ["v2.0.0"])
        engine = self.engine()
        with self.full_disk(engine, lambda: self.guest.operation().get("stage") == "verifying"), \
                self.assertRaisesRegex(engine.Failure, "recovery_failed: .*the app is stopped; state.json could not be "
                                                       "updated: .*no space left.*its data is in"):
            self.command(engine, "update", "--app-only")
        self.assertIsNone(self.guest.app())
        self.assertEqual(self.guest.operation()["stage"], "verifying")
        self.command(engine, "recover")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_full_disk_while_an_app_is_installed_again(self):
        """Nothing has changed its data, so it goes on."""
        self.ready()
        engine, played = self.engine(), []
        play = engine.Instance.play

        def fails_at_the_end(*args, **options):
            play(*args, **options)
            played.append(True)
            raise engine.Failure("forced")
        with harness.unittest.mock.patch.object(engine.Instance, "play", fails_at_the_end), \
                self.full_disk(engine, lambda: played), \
                self.assertRaisesRegex(engine.Failure, "recovery is not finished: .*no space left"):
            self.command(engine, "install")
        self.serves("v1.0.0", "before")
        self.command(engine, "recover")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def unread(self, output, *command, stderr=subprocess.PIPE):
        """Run rack with an output that can't be written: a full disk, or a pipe that nobody reads."""
        if output == "full":
            unwritable = os.open("/dev/full", os.O_WRONLY)
        else:
            reader, unwritable = os.pipe()
            os.close(reader)
        done = subprocess.run([self.guest.shim, *command], env=self.guest.env, stdout=unwritable, stderr=stderr,
                              text=True)
        os.close(unwritable)
        return done

    def test_output_that_cannot_be_written(self):
        """The backup may fail for it, as Ansible does. The app runs again either way."""
        self.ready()
        output = self.guest.root / "mine.tar.zst"
        for unwritable in ("full", "pipe"):
            with self.subTest(unwritable):
                done = self.unread(unwritable, "backup", "--stop", "--output", output)
                self.assertEqual(done.returncode, 1, done.stderr)
                ended = "the command ended, but its output could not be written" in done.stderr
                self.assertRegex(done.stderr.splitlines()[-1], "^rack: ")
                self.assertTrue(ended or "backup abandoned; the app is on v1.0.0" in done.stderr, done.stderr)
                self.assertEqual((output.exists(), self.parts(output)), (ended, []))
                self.assertFalse(ended and unwritable == "full")
                self.settled("v1.0.0")
                output.unlink(missing_ok=True)
                self.assertNotEqual(self.unread(unwritable, "backup", "--stop", stderr=subprocess.STDOUT).returncode, 0)
                self.serves("v1.0.0", "before")
                self.settled("v1.0.0")
                self.assertIn("output could not be written", self.unread(unwritable, "remove").stderr)
                self.assertEqual((self.guest.containers(), self.guest.state()["status"]), ({}, "removed"))
                self.ok(self.guest.rack("install"))

    def test_output_that_cannot_be_written_during_recovery(self):
        """A rollback has playbooks of its own. The output is lost once the new version is being started."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.guest.set("broken", ["v2.0.0"])
        for unwritable in ("full", "pipe"):  # what only prints says so too
            done = self.unread(unwritable, "status")
            self.assertEqual(done.returncode, 1)
            self.assertIn("output could not be written", done.stderr)
        engine = self.engine()
        play, full, before = engine.Instance.play, os.open("/dev/full", os.O_WRONLY), [os.dup(1), os.dup(2)]
        for number in (*before, full):
            self.addCleanup(os.close, number)

        def losing(inst, playbook, step, *args, **options):
            if step == "verify":
                harness.sys.stdout.flush()
                os.dup2(full, 1)
                os.dup2(full, 2)
            return play(inst, playbook, step, *args, **options)
        try:
            with harness.unittest.mock.patch.object(engine.Instance, "play", losing), \
                    self.assertRaisesRegex(engine.Failure, "failed during verifying.*rolled back"):
                self.command(engine, "update", "--app-only")
        finally:
            for number, saved in enumerate(before, 1):
                os.dup2(saved, number)
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")
        self.guest.set("broken", [])
        for unwritable, stage in (("full", "applying"), ("pipe", "verifying")):
            self.guest.set("faults", [{"match": " up ", "do": "hang", "stage": stage}])
            calls = len(self.guest.calls())
            run = self.guest.start("update", "--app-only")
            self.wait_for(lambda stage=stage, calls=calls: self.guest.operation().get("stage") == stage
                          and " up " in self.guest.calls()[calls:].splitlines()[-1], f"the update to reach {stage}")
            os.kill(run.pid, signal.SIGKILL)
            run.wait()
            self.guest.set("faults", [])
            done = self.unread(unwritable, "recover")
            self.assertIn("output could not be written", done.stderr)
            self.serves("v1.0.0", "before")
            self.settled("v1.0.0")

    def test_a_file_that_cannot_be_removed_does_not_keep_the_app_stopped(self):
        self.ready()
        engine, unlink = self.engine(), Path.unlink

        def kept(path, *args, **options):
            if path.name.endswith(".part"):
                raise OSError(errno.EIO, "forced")
            unlink(path, *args, **options)
        with harness.unittest.mock.patch.object(engine, "write_bundle", side_effect=engine.Failure("no")), \
                harness.unittest.mock.patch.object(Path, "unlink", kept), \
                self.assertRaisesRegex(engine.Failure, "recovery is not finished: .*forced"):
            self.command(engine, "backup", "--stop")
        self.serves("v1.0.0", "before")
        self.command(engine, "recover")
        self.settled("v1.0.0")

    def test_include_mounts(self):
        harness.add_mount_app(self.guest.engine)
        library = self.guest.root / "library, $x"
        library.mkdir()
        (library / "note").write_text("text")
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(library))
        self.ok(self.guest.rack("install", "--app", "notes"))
        self.assertIn(f"not included (see --include-mounts): {library}", self.ok(self.guest.rack("backup")))
        self.ok(self.guest.rack("backup", "--include-mounts"))
        without, included = map(harness.unbundled, self.guest.bundles(app="notes"))
        self.assertNotIn("mounts/library/note", without)
        self.assertEqual(included["mounts/library/note"], b"text")
        self.assertEqual(json.loads(included["bundle.json"])["mounts"], {"library": str(library)})

    # Removal

    def test_remove_keeps_the_data(self):
        self.ready(label="kept")
        self.ok(self.guest.rack("backup"))
        bundles = self.guest.bundles()
        for _ in range(2):
            self.assertIn("still in", self.ok(self.guest.rack("remove")))
            self.assertEqual((self.guest.containers(), self.guest.bundles()), ({}, bundles))
            self.assertTrue((self.guest.dir() / "data/mail/mailpit.db").exists())
        self.assertIn("removed", self.ok(self.guest.rack("status")))
        self.fails(self.guest.rack("update", "--app-only"), "is not installed")
        self.guest.publish("v2.0.0", "v1.0.0")
        self.ok(self.guest.rack("install"))
        self.serves("v1.0.0", "before")
        self.assertEqual(self.guest.app()["label"], "kept")

    def test_purge(self):
        self.ready()
        self.ok(self.guest.rack("backup"))
        self.ok(self.guest.rack("remove", "--purge-data"))
        self.assertEqual((self.guest.containers(), self.guest.dir().exists()), ({}, False))
        self.fails(self.guest.rack("remove", "--app", "mailpit"), "no app instance mailpit/default")

    def test_an_empty_or_shortened_name_is_not_the_default_instance(self):
        """`--instance="$NAME"` with NAME unset must not reach another instance, through rack or its engine."""
        self.ready()
        self.ok(self.guest.rack("backup"))
        before, containers = self.guest.tree(), self.guest.containers()
        engine = [harness.PYTHON, self.guest.engine / "bin/rack-engine"]
        for flags, text in ((["--app", "mailpit", "--instance="], "--instance is empty"),
                            (["--app", "mailpit", "--instance", ""], "--instance is empty"),
                            (["--instance="], "--instance is empty"), (["--app="], "--app is empty"),
                            (["--app", "", "--instance", "default"], "--app is empty"),
                            (["--inst=two"], "unrecognized arguments"),
                            (["--app", "mailpit", "--inst", "two"], "unrecognized arguments")):
            for command in ([self.guest.shim], engine):
                with self.subTest(flags, command=command[-1].name):
                    self.fails(self.guest.run(*command, "remove", "--purge-data", *flags), text)
                    self.assertEqual((self.guest.tree(), self.guest.containers()), (before, containers))
        self.fails(self.guest.rack("restore", self.guest.bundles()[0], "--app="), "--app is empty")
        self.fails(self.guest.rack("backup", "--output="), "--output is empty")
        self.assertEqual(self.guest.tree(), before)
        self.serves("v1.0.0", "before")

    def test_a_removal_that_fails_or_is_interrupted(self):
        self.ready()
        self.guest.set("faults", [{"match": "^rm|compose .* (down|rm)", "do": "fail"}])
        self.fails(self.guest.rack("remove", "--purge-data"), "forced failure")
        self.assertTrue((self.guest.dir() / "data/mail/mailpit.db").exists())
        self.guest.set("faults", [])
        self.ok(self.guest.rack("backup"))
        self.assertEqual(self.subjects(self.guest.bundles()[0]), ["before"])
        self.guest.set("faults", [{"match": "^rm|compose .* (down|rm)", "do": "hang"}])
        run = self.guest.start("remove", "--purge-data")
        self.wait_for(lambda: subprocess.run(["grep", "-cE", "^rm|compose .* (down|rm)",
                                              self.guest.docker / "calls.log"], capture_output=True,
                                             text=True).stdout.strip() == "2", "the removal to reach docker")
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        self.guest.set("faults", [])
        self.ok(self.guest.rack("recover"))
        self.assertEqual((self.guest.containers(), self.guest.dir().exists()), ({}, False))

    def test_a_command_right_after_an_interrupted_purge(self):
        """It finishes the purge, and then goes on with an instance that isn't there."""
        self.ready()
        bundle = self.guest.root / "mine.tar.zst"
        self.ok(self.guest.rack("backup", "--output", bundle))
        engine = self.engine()
        self.guest.publish("v2.0.0", "v1.0.0")

        def cut_off():
            inst = engine.Instance("mailpit", "default")
            inst.begin("remove", "applying", purge=True)
            inst.play("remove", "remove", labrack_project=inst.project, labrack_dir=str(inst.dir))
            inst.stage("purging")
            engine.shutil.rmtree(inst.dir / "data")
            inst.mark(owner={})  # its process is gone
        cut_off()
        self.assertIn("removed, with its data", self.ok(self.guest.rack("restore", bundle)))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")
        cut_off()
        done = self.fails(self.guest.rack("backup"), "no app instance mailpit/default")
        self.assertIn("removed, with its data", done.stdout)
        self.assertFalse(self.guest.dir().exists())
        self.ok(self.guest.rack("restore", bundle))
        cut_off()
        self.fails(self.guest.rack("update", "--app-only"), "mailpit/default is not installed")
        self.assertFalse(self.guest.dir().exists())
        self.ok(self.guest.rack("restore", bundle))
        cut_off()
        self.assertIn("removed, with its data", self.ok(self.guest.rack("remove", "--purge-data")))
        self.assertFalse(self.guest.dir().exists())
        self.ok(self.guest.rack("restore", bundle))
        cut_off()
        # The purge took settings.yml too, so the new instance has the default ports: make those free ones.
        manifest = self.guest.engine / "ansible/roles/email-testing/mailpit/apps/mailpit.yml"
        manifest.write_text(manifest.read_text().replace(
            "default: 8025", f"default: {self.guest.ports['default']['http_port']}").replace(
            "default: 1025", f"default: {self.guest.ports['default']['smtp_port']}"))
        self.assertIn("installed v2.0.0", self.ok(self.guest.rack("install", "--app", "mailpit")))
        self.serves("v2.0.0")
        self.settled("v2.0.0")


if __name__ == "__main__":
    harness.main()
