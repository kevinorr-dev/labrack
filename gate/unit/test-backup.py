"""`rack backup` and `rack remove`: what a bundle holds, what a failure leaves, and what a removal keeps."""
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

from fake.zstd import fail as zstd_fails
from labrack import Failure, backups, containers, place, state
from labrack.instance import Instance
from unit import guest
from unit.guest import Killed, fail, kill

CONTAINER = "labrack-mailpit-default-mailpit-1"


def no_links(*_, **__):
    raise PermissionError(errno.EPERM, "forced: no hard links on this filesystem")


class Unwritable:
    """Output on a full disk, or to a pipe that nobody reads."""

    def write(self, _):
        raise OSError(errno.ENOSPC, "forced: no space left on device")

    flush = lambda self: self.write("")  # noqa: E731


class Backup(guest.GuestCase):
    def ready(self, **options):
        self.install("v1.0.0", **options)
        self.guest.send("before")

    def parts(self, output):
        return [path for path in output.parent.iterdir() if path.name.endswith(".part")]

    def subjects(self, bundle):
        """The messages in a bundle's database."""
        return json.loads(guest.unbundled(bundle)["data/mail/mailpit.db"])["messages"]

    def test_a_live_backup(self):
        self.ready(secrets={"ui_auth": guest.PASSWORD}, label="mine")
        self.docker.calls.clear()
        done = self.ok(self.guest.rack("backup"))
        self.assertEqual({call.split()[0] for call in self.docker.calls}, {"ps"}, "the app was restarted")
        [bundle] = self.guest.bundles()
        self.assertIn(str(bundle), done)
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        self.assertRegex(bundle.name, r"^manual-mailpit-default-\d{8}T\d{12}Z\.tar\.zst$")
        held = guest.unbundled(bundle)
        self.assertEqual(sorted(held), ["bundle.json", "data", "data/mail", "data/mail/mailpit.db", "secrets.yml",
                                        "settings.yml"])
        self.assertEqual(json.loads(held["secrets.yml"]), {"ui_auth": guest.PASSWORD})
        self.assertEqual(json.loads(held["settings.yml"])["label"], "mine")
        meta, after = json.loads(held["bundle.json"]), self.guest.state()
        self.assertEqual({key: meta[key] for key in ("bundle_schema", "app", "source_origin", "app_version",
                                                     "artifacts", "engine_release")},
                         {"bundle_schema": 1, "app": "mailpit", "source_origin": "https://github.com/axllent/mailpit",
                          "app_version": "v1.0.0", "artifacts": after["artifacts"], "engine_release": "v0.1.0"})
        self.assertRegex(meta["created_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual({name: entry["sha256"] for name, entry in meta["entries"].items() if "sha256" in entry},
                         {name: hashlib.sha256(content).hexdigest() for name, content in held.items()
                          if content is not None and name != "bundle.json"})
        self.assertEqual(self.subjects(bundle), ["before"])
        self.assertIsNone(after.get("pending_operation"))
        self.leaves_nothing_behind()

    def test_output_stop_and_check(self):
        self.ready()
        before = self.guest.state()
        self.docker.calls.clear()
        self.assertIn("v1.0.0", self.ok(self.guest.rack("backup", "--check")))
        self.assertEqual((self.guest.bundles(), self.guest.state()), ([], before))
        self.assertNotIn(f"stop {CONTAINER}", self.docker.calls)
        directory = self.root / "it's $HOME {{ 7 * 7 }}, ok"
        directory.mkdir()
        self.ok(self.guest.rack("backup", "--output", directory, "--stop"))
        [bundle] = directory.iterdir()
        self.assertEqual((bundle.stat().st_mode & 0o777, self.subjects(bundle)), (0o600, ["before"]))
        self.assertIn(f"stop {CONTAINER}", self.docker.calls)
        self.serves("v1.0.0", "before")
        self.fails(self.guest.rack("backup", "--output", bundle), "exists already")
        self.fails(self.guest.rack("backup", "--output", directory / "no/where.tar.zst"), "is not a directory")
        self.fails(self.guest.rack("backup", "--output", self.guest.dir() / "data/inside.tar.zst"), "inside the data")
        with contextlib.chdir(directory):
            self.ok(self.guest.rack("backup", "--output", "named.tar.zst"))
        self.assertEqual(self.subjects(directory / "named.tar.zst"), ["before"])

    def test_an_app_that_was_stopped_stays_stopped(self):
        self.ready()
        self.docker.stop([CONTAINER])
        self.ok(self.guest.rack("backup", "--stop"))
        self.assertIsNone(self.guest.app())
        self.assertEqual(self.subjects(self.guest.bundles()[0]), ["before"])

    def test_a_failure_leaves_no_file_and_the_app_running(self):
        self.ready()
        output = self.root / "mine.tar.zst"
        self.guest.zstd.act = zstd_fails
        for flags in ([], ["--stop"], ["--stop", "--output", output]):
            self.fails(self.guest.rack("backup", *flags), "backup failed during backing_up", "forced zstd failure")
            self.assertEqual((self.guest.bundles(), output.exists(), self.parts(output)),
                             ([], False, []))
            self.serves("v1.0.0", "before")
            self.settled("v1.0.0")

    def test_a_failure_after_the_bundle_has_its_name(self):
        """Every step from the rename to the end of the operation fails once, by an error and by a kill."""
        self.ready()
        output = self.root / "mine.tar.zst"
        real = {name: getattr(state, name) for name in ("sync_dir", "write")}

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
                    with patch.object(state, name.partition("-")[0], failing(name, error)):
                        with self.assertRaises((Failure, Killed)) as caught:
                            self.command("backup", "--output", output)
                    self.assertEqual(done, [name])
                    ended = name == "write-late" and isinstance(error, Killed)  # it had reached the disk
                    if isinstance(error, Killed) and not ended:
                        self.assertTrue(output.exists())
                        self.command("recover")
                    elif not ended:
                        self.assertIn("backup abandoned", str(caught.exception))
                    self.assertEqual(output.exists(), ended)
                    self.assertNotIn("pending_operation", self.guest.state())
                    output.unlink(missing_ok=True)
                    self.command("backup", "--output", output)  # the same one can be tried again
                    self.assertEqual(self.subjects(output), ["before"])
                    output.unlink()
        self.serves("v1.0.0", "before")

    def test_a_file_that_is_not_ours_stays(self):
        """Something else takes the name while the bundle is written: it is neither replaced nor removed."""
        self.ready()
        output = self.root / "mine.tar.zst"
        write = backups.write_bundle

        def slow(*args, **options):
            made = write(*args, **options)
            output.write_text("someone else's")
            return made
        with patch.object(backups, "write_bundle", slow), \
                self.assertRaisesRegex(Failure, "exists already; backup abandoned"):
            self.command("backup", "--output", output)
        self.assertEqual(output.read_text(), "someone else's")
        self.settled("v1.0.0")

    def test_a_copy_of_our_bundle_that_is_not_ours_stays(self):
        """Another writer's file has the very bytes and time of our own, and still is not ours to remove."""
        self.ready()
        output = self.root / "mine.tar.zst"
        publish = place.publish

        def taken(source, target):
            """It has the name first."""
            shutil.copy2(source, target)
            theirs.append(place.identity(target))
            publish(source, target)

        def taken_and_killed_before(source, target):
            shutil.copy2(source, target)
            theirs.append(place.identity(target))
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
            theirs.append(place.identity(target))
            raise OSError("forced")
        for act in (taken, taken_and_killed_before, taken_and_killed_after, replaced):
            for links in (True, False):
                for cut_off in (False, True):  # recovery itself, after it has dealt with the files
                    with self.subTest(act.__name__, links=links, cut_off=cut_off):
                        theirs = []
                        after_files = patch.object(Instance, "give_up", side_effect=Killed) if cut_off \
                            else contextlib.nullcontext()
                        with patch.object(place, "publish", act), after_files, \
                                patch.object(os, "link", os.link if links else no_links), \
                                self.assertRaises((Failure, Killed)):
                            self.command("backup", "--output", output)
                        if cut_off:
                            with after_files, self.assertRaises(Killed):
                                self.command("recover")
                        if self.guest.operation():
                            self.command("recover")
                        self.assertEqual([place.identity(output)], theirs)
                        self.assertEqual((self.subjects(output), self.parts(output)), (["before"], []))
                        self.assertNotIn("pending_operation", self.guest.state())
                        output.unlink()
        self.settled("v1.0.0")

    def test_replacement_while_abandoning_a_published_bundle(self):
        self.ready()
        output, replacement = self.root / "archive", self.root / "replacement"
        identity, rename, moved = place.identity, os.rename, []

        def replace(path):
            result = identity(path)
            if Path(path) == output and replacement.exists():
                replacement.replace(output)
            return result

        def interrupt(source, destination, **options):
            rename(source, destination, **options)
            if Path(source) == output:
                moved.append(Path(destination))
                raise Killed

        for cut in (False, True):
            with self.subTest(cut=cut):
                with patch.object(Instance, "finish", side_effect=Killed):
                    self.killed("backup", "--output", output)
                replacement.write_text("theirs")
                with patch.object(place, "identity", replace):
                    if cut:
                        with patch.object(os, "rename", interrupt):
                            self.killed("recover")
                        output.write_text("newer")
                    else:
                        self.command("recover")
                report = self.ok(self.guest.rack("recover"))
                self.assertEqual(output.read_text(), "newer" if cut else "theirs")
                if cut:
                    [saved] = moved
                    self.assertEqual(saved.read_text(), "theirs")
                    self.assertIn(str(saved), report)
                output.unlink()
                self.settled("v1.0.0")

    def test_killed_while_the_bundle_gets_its_name(self):
        """Between the two names, and right after: it is our own file, and goes."""
        self.ready()
        output = self.root / "mine.tar.zst"
        publish = place.publish

        def killed_after(source, target):
            publish(source, target)
            raise Killed

        def kept(path, *args, **options):
            if str(path).endswith(".part"):
                raise Killed
            unlink(path, *args, **options)
        unlink = os.unlink
        for name, links, parts, patched in (
                ("two names", True, 1, patch.object(os, "unlink", kept)),
                ("linked", True, 0, patch.object(place, "publish", killed_after)),
                ("renamed", False, 0, patch.object(place, "publish", killed_after))):
            with self.subTest(name):
                with patched, patch.object(os, "link", os.link if links else no_links), self.assertRaises(Killed):
                    self.command("backup", "--output", output)
                self.assertEqual((output.exists(), len(self.parts(output))), (True, parts))
                self.command("recover")
                self.assertEqual((output.exists(), self.parts(output)), (False, []))
        self.settled("v1.0.0")

    def test_a_place_that_rack_cleans_up_is_refused(self):
        """Anything of Labrack's but the instance's own backups/, where only the automatic names are taken."""
        self.ready()
        two = self.guest.dir("two")
        (two / "backups").mkdir(parents=True)
        (self.root / "link").symlink_to(self.guest.dir())
        before = self.guest.tree()
        number = "0123456789abcdef"
        for path in (self.guest.dir() / f".staging-{number}", self.guest.dir() / f".old-{number}",
                     self.guest.dir() / ".state.json.1-1.tmp", self.guest.dir() / "mine.tar.zst",
                     self.root / f"link/.staging-{number}", self.guest.dir() / f"backups/../.old-{number}",
                     two / f".old-{number}", two / "backups/pre-update-20190101T000000000000Z.tar.zst", two,
                     self.guest.engine.parent / "mine", self.guest.opt / "runtime/mine",
                     self.root / "var/log/labrack/mailpit/default/0.log"):
            for flags in ([], ["--check"]):
                with self.subTest(path, flags=flags):
                    self.fails(self.guest.rack("backup", "--app", "mailpit", "--output", path, *flags),
                               "which rack manages")
                    self.assertEqual(self.guest.tree().keys(), before.keys())
        for name in (f".staging-{number}", f".old-{number}"):  # outside, and in backups/, nothing takes these names
            for path in (self.root / name, self.guest.dir() / "backups" / name):
                self.ok(self.guest.rack("backup", "--output", path))
                self.assertEqual(self.subjects(path), ["before"])

    def two(self):
        """A second instance, whose bundles hold the message `two`."""
        self.guest.settings("two")
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", "two"))
        self.guest.send("two", "two")

    def test_two_instances_that_share_an_output(self):
        """The second one's whole backup runs at each point of the first one's where another writer could show."""
        self.ready()
        self.two()
        output = self.root / "mine.tar.zst"
        real = {"write_bundle": backups.write_bundle, "mark": Instance.mark}

        def second():
            self.ok(self.guest.rack("backup", "--app", "mailpit", "--instance", "two", "--output", output))

        def early(inst, *args, **options):
            if inst.name == "default":
                second()
            return real["write_bundle"](inst, *args, **options)

        def late(inst, *args, **options):  # its name is recorded, and not taken yet
            real["mark"](inst, *args, **options)
            if "published" in options and inst.name == "default":
                self.assertEqual(len(self.parts(output)), 1)
                second()
        for name, patched in (("early", patch.object(backups, "write_bundle", early)),
                            ("late", patch.object(Instance, "mark", late))):
            for links in (True, False):
                with self.subTest(name, links=links), patched, patch.object(
                        os, "link", os.link if links else no_links):
                    with self.assertRaisesRegex(Failure, "exists already; backup abandoned"):
                        self.command("backup", "--output", output)
                self.assertEqual((self.subjects(output), self.parts(output)), (["two"], []))
                output.unlink()
        with patch.object(os, "link", no_links):
            self.command("backup", "--output", output)
        self.assertEqual((self.subjects(output), self.parts(output)), (["before"], []))

    def test_another_writers_part_file_stays(self):
        self.ready()
        output = self.root / "mine.tar.zst"
        write, theirs = backups.write_bundle, output.with_name("mine.tar.zst.part")

        def meanwhile(*args, **options):
            theirs.write_text("someone else's")
            return write(*args, **options)
        with patch.object(backups, "write_bundle", meanwhile):
            self.command("backup", "--output", output)
        self.assertEqual((theirs.read_text(), self.subjects(output)), ("someone else's", ["before"]))

    def test_tidying_up_cannot_fail_a_backup(self):
        self.ready()
        output = self.root / "mine.tar.zst"
        with patch.object(place, "remove", side_effect=OSError("forced")):
            (self.guest.dir() / f".old-{'0' * 16}").mkdir()
            self.command("backup", "--output", output)
        self.assertEqual(self.subjects(output), ["before"])
        self.ok(self.guest.rack("backup"))  # the next one takes what was left
        self.settled("v1.0.0")

    def test_an_app_that_was_never_installed_makes_no_bundle(self):
        """Its bundle would name no version, so no restore could take it. An app that was removed still has one."""
        self.guest.publish("v1.0.0")
        self.guest.settings()
        self.docker.broken = ["v1.0.0"]
        self.fails(self.guest.rack("install", "--app", "mailpit"), "its containers were removed")
        (self.guest.dir() / "data/mail/kept").write_text("mine")
        found, output = self.guest.state(), self.root / "mine.tar.zst"
        for flags in ([], ["--check"], ["--output", output], ["--output", output, "--check"], ["--stop"]):
            self.fails(self.guest.rack("backup", *flags), "was never installed", "run `rack install`")
            self.assertEqual((self.guest.state(), self.guest.bundles(), output.exists()), (found, [], False))
        self.docker.broken = []
        self.install("v1.0.0", "two")
        self.ok(self.guest.rack("backup", "--app", "mailpit", "--instance", "two", "--output", output))
        self.ok(self.guest.rack("remove", "--app", "mailpit", "--instance", "two", "--purge-data"))  # it has the ports
        self.ok(self.guest.rack("restore", output))  # it still saves the data that no manual backup would
        [saved] = self.guest.bundles("pre-restore-*")
        self.assertEqual(guest.unbundled(saved)["data/mail/kept"], b"mine")
        self.assertFalse((self.guest.dir() / "data/mail/kept").exists())
        self.ok(self.guest.rack("remove"))
        self.ok(self.guest.rack("backup", "--output", f"{output}.2"))
        self.ok(self.guest.rack("restore", f"{output}.2"))

    def test_settings_or_secrets_that_no_restore_takes(self):
        """They are refused before the app is touched, whether it runs, is stopped or was removed."""
        self.ready(secrets={"ui_auth": guest.PASSWORD})
        output = self.root / "mine.tar.zst"
        self.ok(self.guest.rack("backup", "--output", output))
        good = {name: (self.guest.dir() / name).read_text() for name in ("settings.yml", "secrets.yml")}

        def refused():
            for name, value, text in (("secrets.yml", {"ui_auth": "no-colon"}, "secrets.yml: ui_auth must be"),
                                      ("secrets.yml", {"other": "x"}, "'other' is not a secret of Mailpit"),
                                      ("settings.yml", {"http_port": 0}, "settings.yml: http_port must be a port")):
                (self.guest.dir() / name).write_text(json.dumps(value))
                found = self.guest.state()
                self.docker.calls.clear()
                for flags in ([], ["--stop"], ["--check"], ["--stop", "--check"]):
                    with self.subTest(value, flags=flags, status=found["status"]):
                        done = self.fails(self.guest.rack("backup", *flags), text)
                        self.assertNotIn("no-colon", done.stdout + done.stderr)
                        self.assertEqual((self.guest.state(), self.guest.bundles()), (found, []))
                        self.assertNotIn(f"stop {CONTAINER}", self.docker.calls)
                (self.guest.dir() / name).write_text(good[name])
        refused()
        self.docker.stop([CONTAINER])
        refused()
        self.ok(self.guest.rack("remove"))
        refused()
        (self.guest.dir() / "secrets.yml").unlink()  # this is no secrets, which a restore takes
        self.ok(self.guest.rack("backup", "--check"))
        self.ok(self.guest.rack("backup", "--output", f"{output}.2"))
        (self.guest.dir() / "secrets.yml").write_text('{"ui_auth": "no-colon"}')
        self.ok(self.guest.rack("restore", f"{output}.2"))  # what it replaces is saved as it is
        [saved] = self.guest.bundles("pre-restore-*")
        self.assertEqual(json.loads(guest.unbundled(saved)["secrets.yml"]), {"ui_auth": "no-colon"})
        self.serves("v1.0.0", "before")

    def test_interrupted_while_the_app_is_stopped(self):
        self.ready()
        output = self.root / "mine.tar.zst"
        self.guest.zstd.act = kill
        self.killed("backup", "--stop", "--output", output)
        self.assertEqual((len(self.parts(output)), self.guest.app()), (1, None))
        self.assertIn("backup was interrupted", self.ok(self.guest.rack("recover")))
        self.assertEqual((output.exists(), self.parts(output)), (False, []))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def full_disk(self, still_full):
        """state.write fails for want of space whenever still_full() says so."""
        write = state.write

        def full(*args):
            if still_full():
                raise OSError(errno.ENOSPC, "forced: no space left on device")
            write(*args)
        return patch.object(state, "write", full)

    def test_a_full_disk_while_the_app_is_stopped(self):
        """The unfinished bundle takes the last space. The app is started again, whether or not deleting it helps."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        parts = []

        def filled(inst, *_, **__):
            self.assertEqual(self.docker.running(inst.project), [])
            parts.append(Path(inst.operation["part"]))
            parts[-1].write_text("half")
            raise OSError(errno.ENOSPC, "forced: no space left on device")
        for command in (["backup", "--stop"], ["update", "--app-only"]):
            for sustained in (False, True):
                with self.subTest(command, sustained=sustained):
                    parts.clear()
                    with patch.object(backups, "write_bundle", filled), \
                            self.full_disk(lambda sustained=sustained: parts and (
                                sustained or parts[0].exists())), \
                            self.assertRaisesRegex(Failure, "recovery is not finished: .*no space left"
                                                   if sustained else "abandoned; the app is on v1.0.0"):
                        self.command(*command)
                    self.assertFalse(parts[0].exists())
                    self.serves("v1.0.0", "before")
                    self.assertEqual(self.guest.operation().get("stage"), "backing_up" if sustained else None)
                    if sustained:
                        self.command("recover")
                    self.settled("v1.0.0")

    def test_a_full_disk_after_an_interruption(self):
        """A failed claim still serializes cleanup and restart, even if cleanup cannot free enough space."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        start, automatic = containers.start, backups.automatic_backup

        def serialized(docker, names):
            fd = os.open(self.guest.dir().parent.parent, os.O_DIRECTORY)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            start(docker, names)

        def published(inst, kind):
            automatic(inst, kind)
            raise Killed

        for complete in (False, True):
            for sustained in (False, True):
                with self.subTest(complete=complete, sustained=sustained):
                    if complete:
                        with patch.object(backups, "automatic_backup", published):
                            self.killed("update", "--app-only")
                        output = Path(self.guest.operation()["backup"]["path"])
                    else:
                        self.guest.zstd.act = kill
                        self.killed("backup", "--stop")
                        output = Path(self.guest.operation()["part"])
                    self.assertTrue(output.exists())
                    self.assertIsNone(self.guest.app())
                    before = self.guest.state()
                    with self.full_disk((lambda: True) if sustained else output.exists), \
                            patch.object(Path, "mkdir", side_effect=OSError(errno.ENOSPC, "no room for a directory")), \
                            patch.object(containers, "start", serialized):
                        if sustained:
                            with self.assertRaisesRegex(Failure, "no space left.*rack recover"):
                                self.command("recover")
                            self.assertEqual(self.guest.state(), before)
                        else:
                            self.command("recover")
                    self.assertFalse(output.exists())
                    self.serves("v1.0.0", "before")
                    if sustained:
                        self.command("recover")
                    self.settled("v1.0.0")

    def test_a_full_disk_after_applying_begins(self):
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.faults("--no-start", kill)
        self.killed("update", "--app-only")
        operation = self.guest.operation()
        self.assertEqual(operation["stage"], "applying")
        backup = Path(operation["backup"]["path"])
        with self.full_disk(lambda: True), self.assertRaisesRegex(OSError, "no space left"):
            self.command("recover")
        self.assertEqual(self.subjects(backup), ["before"])
        self.command("recover")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_full_disk_while_an_update_is_undone(self):
        """The prior version can't be put back for good, so the app is stopped, although that can't be recorded."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.docker.broken = ["v2.0.0"]
        with self.full_disk(lambda: self.guest.operation().get("stage") == "verifying"), \
                self.assertRaisesRegex(Failure, "recovery_failed: .*the app is stopped; state.json could not be "
                                                       "updated: .*no space left.*its data is in"):
            self.command("update", "--app-only")
        self.assertIsNone(self.guest.app())
        self.assertEqual(self.guest.operation()["stage"], "verifying")
        self.command("recover")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_full_disk_while_an_app_is_installed_again(self):
        """Nothing has changed its data, so it goes on."""
        self.ready()
        play, played = Instance.play, []

        def fails_at_the_end(*args, **options):
            play(*args, **options)
            played.append(True)
            raise Failure("forced")
        with patch.object(Instance, "play", fails_at_the_end), \
                self.full_disk(lambda: played), \
                self.assertRaisesRegex(Failure, "recovery is not finished: .*no space left"):
            self.command("install")
        self.serves("v1.0.0", "before")
        self.command("recover")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_output_that_cannot_be_written(self):
        """An operation may fail for it, as Ansible does. Its recovery doesn't, whatever that prints."""
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.fails(self.guest.rack("backup", "--stop", out=Unwritable()), "backup abandoned; the app is on v1.0.0")
        self.settled("v1.0.0")
        self.fails(self.guest.rack("update", "--app-only", out=Unwritable()), "failed during preflight")
        self.settled("v1.0.0")
        for stage in ("applying", "verifying"):
            self.faults("^up", kill, stage)
            self.killed("update", "--app-only")
            self.guest.rack("recover", out=Unwritable())
            self.serves("v1.0.0", "before")
            self.settled("v1.0.0")
        self.guest.rack("remove", out=Unwritable())
        self.assertEqual((self.guest.containers(), self.guest.state()["status"]), ({}, "removed"))

    def test_output_that_is_lost_during_an_update(self):
        self.ready()
        self.guest.publish("v2.0.0", "v1.0.0")
        lost = Unwritable()
        write, lost.write = lost.write, lambda _: None

        def lose():
            lost.write = write
        self.guest.ansible.after = {"apply": lose}
        self.fails(self.guest.rack("update", "--app-only", out=lost), "failed during verifying", "rolled back")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_file_that_cannot_be_removed_does_not_keep_the_app_stopped(self):
        self.ready()
        unlink = Path.unlink

        def kept(path, *args, **options):
            if path.name.endswith(".part"):
                raise OSError(errno.EIO, "forced")
            unlink(path, *args, **options)
        with patch.object(backups, "write_bundle", side_effect=Failure("no")), \
                patch.object(Path, "unlink", kept), \
                self.assertRaisesRegex(Failure, "recovery is not finished: .*forced"):
            self.command("backup", "--stop")
        self.serves("v1.0.0", "before")
        self.command("recover")
        self.settled("v1.0.0")

    def test_include_mounts(self):
        guest.add_mount_app(self.guest.engine)
        library = self.root / "library, $x"
        library.mkdir()
        (library / "note").write_text("text")
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(library))
        self.ok(self.guest.rack("install", "--app", "notes"))
        self.assertIn(f"not included (see --include-mounts): {library}", self.ok(self.guest.rack("backup")))
        self.ok(self.guest.rack("backup", "--include-mounts"))
        without, included = map(guest.unbundled, self.guest.bundles(app="notes"))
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
        for flags, text in ((["--app", "mailpit", "--instance="], "--instance is empty"),
                            (["--app", "mailpit", "--instance", ""], "--instance is empty"),
                            (["--instance="], "--instance is empty"), (["--app="], "--app is empty"),
                            (["--app", "", "--instance", "default"], "--app is empty"),
                            (["--inst=two"], "unrecognized arguments"),
                            (["--app", "mailpit", "--inst", "two"], "unrecognized arguments")):
            with self.subTest(flags):
                self.fails(self.guest.rack("remove", "--purge-data", *flags), text)
                with contextlib.redirect_stderr(io.StringIO()) as printed, \
                        self.assertRaises((Failure, SystemExit)) as refused:
                    self.guest.engine_main([self.guest.engine / "bin/rack-engine", "remove", "--purge-data", *flags])
                self.assertIn(text, f"{refused.exception} {printed.getvalue()}")
                self.assertEqual((self.guest.tree(), self.guest.containers()), (before, containers))
        self.fails(self.guest.rack("restore", self.guest.bundles()[0], "--app="), "--app is empty")
        self.fails(self.guest.rack("backup", "--output="), "--output is empty")
        self.assertEqual(self.guest.tree(), before)
        self.serves("v1.0.0", "before")

    def test_a_removal_that_fails_or_is_interrupted(self):
        self.ready()
        self.faults("^rm", fail)
        self.fails(self.guest.rack("remove", "--purge-data"), "forced failure")
        self.assertTrue((self.guest.dir() / "data/mail/mailpit.db").exists())
        self.docker.faults = []
        self.ok(self.guest.rack("backup"))
        self.assertEqual(self.subjects(self.guest.bundles()[0]), ["before"])
        self.faults("^rm", kill)
        self.killed("remove", "--purge-data")
        self.ok(self.guest.rack("recover"))
        self.assertEqual((self.guest.containers(), self.guest.dir().exists()), ({}, False))

    def test_a_command_right_after_an_interrupted_purge(self):
        """It finishes the purge, and then goes on with an instance that isn't there."""
        self.ready()
        bundle = self.root / "mine.tar.zst"
        self.ok(self.guest.rack("backup", "--output", bundle))
        self.guest.publish("v2.0.0", "v1.0.0")

        def cut_off():
            inst = self.guest.instance()
            inst.begin("remove", "applying", purge=True)
            inst.play("remove", "remove", labrack_project=inst.project, labrack_dir=str(inst.dir))
            with contextlib.redirect_stdout(io.StringIO()):
                inst.stage("purging")
            shutil.rmtree(inst.dir / "data")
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
        self.assertIn("installed v2.0.0", self.ok(self.guest.rack("install", "--app", "mailpit")))
        self.serves("v2.0.0")
        self.settled("v2.0.0")
