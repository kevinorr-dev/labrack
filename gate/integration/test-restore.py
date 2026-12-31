#!/usr/bin/env python3
"""`rack restore`: into a fresh guest, over existing data, from a bundle that can't be trusted, and when it fails."""
import json
import os
import re
import signal
from pathlib import Path

import harness

HOSTILE = "docker.io/example/other"


class Restore(harness.GuestCase):
    def bundle(self, **settings):
        """A bundle of v1.0.0 with the message `old`, outside the instance. The instance stays."""
        self.install("v1.0.0", **settings)
        self.guest.send("old")
        path = self.guest.root / "it's $HOME, {{ 1 }}.tar.zst"
        self.ok(self.guest.rack("backup", "--output", path))
        return path

    def moved_on(self, **settings):
        """Update the instance to v2.0.0, with another message and other settings."""
        self.guest.publish("v2.0.0", "v1.0.0")
        self.ok(self.guest.rack("update", "--app-only"))
        self.guest.settings(label="new", **settings)
        self.ok(self.guest.rack("install"))
        self.guest.send("new")

    def live(self):
        """The instance's files, without what a running SQLite changes by itself."""
        return {path: content for path, content in self.guest.tree().items() if "/apps/" in path}

    def test_into_a_fresh_guest(self):
        bundle = self.bundle(secrets={"ui_auth": harness.PASSWORD}, label="mine")
        artifacts, ports = self.guest.state()["artifacts"], self.guest.ports
        self.guest.run("docker", "fake-end")
        fresh = harness.Guest(self.upstream)
        self.addCleanup(fresh.close)
        copy = Path(fresh.root / "copy.tar.zst")
        copy.write_bytes(bundle.read_bytes())
        self.guest, fresh.ports = fresh, ports
        fresh.registry = [f"{item['image']}:{item['tag']}@{item['digest']}" for item in artifacts.values()]
        fresh.publish("v2.0.0", "v1.0.0")
        self.upstream.requests.clear()
        self.ok(fresh.rack("restore", copy))
        self.assertEqual(self.upstream.requests, [], "the version is the bundle's, so nothing is looked up")
        self.assertEqual((fresh.state()["app_version"], fresh.state()["artifacts"]), ("v1.0.0", artifacts))
        self.assertIsNone(fresh.app(), "the restored password is not asked for")
        app = fresh.app(password=harness.PASSWORD)
        self.assertEqual((app["version"], app["label"], app["messages"]), ("v1.0.0", "mine", ["old"]))
        self.assertEqual(json.loads((fresh.dir() / "secrets.yml").read_text()), {"ui_auth": harness.PASSWORD})
        self.assertEqual((fresh.dir() / "secrets.yml").stat().st_mode & 0o777, 0o600)
        self.assertEqual(fresh.bundles(), [])
        self.assertEqual(next(iter(fresh.containers().values()))["restart"], "unless-stopped")
        self.leaves_nothing_behind()

    def test_over_existing_data(self):
        bundle = self.bundle(label="old")
        self.moved_on()
        (self.guest.dir() / "data/mail/stray").write_text("not in the bundle")
        compose = self.guest.dir() / "docker-compose.yml"
        compose.write_text("services: {}\n")
        self.ok(self.guest.rack("restore", bundle))
        self.serves("v1.0.0", "old")
        self.assertEqual(self.guest.app()["label"], "old")
        self.assertFalse((self.guest.dir() / "data/mail/stray").exists())
        self.assertIn("Rendered by Labrack", compose.read_text())
        self.settled("v1.0.0")
        [before] = self.guest.bundles("pre-restore-*")
        held = harness.unbundled(before)
        self.assertIn(b"new", held["data/mail/mailpit.db"] + held.get("data/mail/mailpit.db-wal", b""))
        self.assertEqual(json.loads(held["settings.yml"])["label"], "new")
        self.assertEqual(json.loads(held["bundle.json"])["app_version"], "v2.0.0")
        self.ok(self.guest.rack("restore", before))  # and back again
        self.serves("v2.0.0", "old", "new")

    def test_a_failure_puts_the_data_back(self):
        bundle = self.bundle(label="old")
        self.moved_on()
        self.guest.set("broken", ["v1.0.0"])
        self.fails(self.guest.rack("restore", bundle), "restore failed during verifying", "rolled back")
        self.serves("v2.0.0", "old", "new")
        self.assertEqual(self.guest.app()["label"], "new")
        self.settled("v2.0.0")

    def test_the_last_deploy_can_still_be_undone(self):
        """The restored version works until it gets its normal restart policy: by failing there, or being cut off."""
        bundle = self.bundle(label="old")
        self.moved_on()
        self.guest.set("broken", ["v1.0.0 unless-stopped"])
        done = self.fails(self.guest.rack("restore", bundle), "restore failed during verifying", "rolled back")
        self.assertIn("Restore the normal restart policy", done.stdout.partition("restore: verifying")[2])
        self.serves("v2.0.0", "old", "new")
        self.assertEqual(self.guest.app()["label"], "new")
        self.settled("v2.0.0")
        run = self.guest.start("restore", str(bundle))
        self.wait_for(lambda: "unless-stopped" in {c["restart"] for c in self.guest.containers().values()
                                                   if ":v1.0.0@" in c["image"]}, "the restore's last deploy")
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        self.assertIn("rolled back", self.ok(self.guest.rack("recover")))
        self.serves("v2.0.0", "old", "new")
        self.settled("v2.0.0")
        self.guest.set("broken", ["v1.0.0 unless-stopped", "v2.0.0"])
        self.fails(self.guest.rack("restore", bundle), "recovery_failed", "the app is stopped", "pre-restore-")
        self.assertIsNone(self.guest.app())
        self.assertEqual(self.guest.state()["status"], "recovery_failed")
        self.guest.set("broken", [])
        self.ok(self.guest.rack("recover"))
        self.serves("v2.0.0", "old", "new")

    def test_a_failure_after_which_nothing_works(self):
        bundle = self.bundle()
        self.moved_on()
        self.guest.set("broken", ["v1.0.0", "v2.0.0"])
        self.fails(self.guest.rack("restore", bundle), "recovery_failed", "the app is stopped", "pre-restore-")
        self.assertEqual(self.guest.state()["status"], "recovery_failed")
        self.assertIsNone(self.guest.app())
        self.guest.set("broken", ["v1.0.0"])
        self.ok(self.guest.rack("recover"))
        self.serves("v2.0.0", "old", "new")
        self.guest.set("broken", [])
        self.ok(self.guest.rack("restore", bundle))
        self.serves("v1.0.0", "old")

    def test_a_restore_ends_a_failed_recovery(self):
        bundle = self.bundle()
        self.guest.publish("v2.0.0", "v1.0.0")
        self.guest.set("broken", ["v1.0.0", "v2.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "recovery_failed")
        (self.guest.dir() / "settings.yml").write_text("bad: 1\n")
        self.guest.set("broken", [])
        self.ok(self.guest.rack("restore", bundle))
        self.serves("v1.0.0", "old")
        self.settled("v1.0.0")

    def test_a_failed_recovery_outlives_what_should_have_replaced_it(self):
        """A bad bundle, a restore that fails or is cut off, and a failed removal: `rack recover` still works after."""
        bundle, bad = self.bundle(), self.guest.root / "bad.tar.zst"
        bad.write_bytes(b"not a bundle")
        self.guest.publish("v2.0.0", "v1.0.0")
        self.guest.set("broken", ["v1.0.0", "v2.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "recovery_failed")
        failed = self.guest.state()

        def still_failed():
            self.assertEqual(self.guest.state(), failed)
            self.assertTrue(Path(failed["pending_operation"]["backup"]["path"]).exists())
            self.assertIsNone(self.guest.app())
        again = "the update whose recovery failed before still has to be recovered: run `rack recover`"
        self.fails(self.guest.rack("restore", bad, "--app", "mailpit"), "failed during preflight", again)
        still_failed()
        for _ in range(4):  # more than retention keeps of an older backup's kind
            self.fails(self.guest.rack("restore", bundle), "failed during verifying", "rolled back", again)
            still_failed()
        self.guest.set("faults", [{"match": "^ps --all", "do": "fail"}])
        for flags in ([], ["--purge-data"]):
            self.fails(self.guest.rack("remove", *flags), "forced failure")
            still_failed()
        for match, stage in (("^pull", "preflight"), (" up ", "verifying")):
            self.guest.set("faults", [{"match": match, "do": "hang", "stage": stage}])
            calls = len(self.guest.calls())
            run = self.guest.start("restore", str(bundle))
            self.wait_for(lambda calls=calls, match=match, stage=stage: self.guest.operation().get("stage") == stage
                          and re.search(match, self.guest.calls()[calls:], re.M), "the restore to hang")
            os.kill(run.pid, signal.SIGKILL)
            run.wait()
            self.guest.set("faults", [])
            self.fails(self.guest.rack("backup"), "recovery failed before")  # it undoes only the restore
            still_failed()
        self.guest.set("broken", [])
        self.assertIn("rolled back", self.ok(self.guest.rack("recover")))
        self.serves("v1.0.0", "old")
        self.settled("v1.0.0")

    def test_a_failed_recovery_after_a_failed_recovery(self):
        """`rack recover` goes back through both, to files that no backup holds: only what the first restore moved."""
        bundle = self.bundle()
        self.ok(self.guest.rack("remove", "--purge-data"))
        self.guest.settings(label="mine")
        settings = (self.guest.dir() / "settings.yml").read_text()
        self.guest.set("broken", ["v1.0.0"])
        self.guest.set("faults", [{"match": "^ps --all", "do": "fail"}])
        for _ in range(2):
            self.fails(self.guest.rack("restore", bundle), "failed", "recovery_failed")
        self.assertIsNotNone(self.guest.operation()["failed_before"]["id"])
        self.fails(self.guest.rack("recover"), "recovery_failed")
        self.guest.set("faults", [])
        self.assertEqual(self.ok(self.guest.rack("recover")).count("rolled back"), 2)
        self.assertEqual((self.guest.dir() / "settings.yml").read_text(), settings)
        self.assertEqual((self.guest.state()["status"], self.guest.operation(), self.guest.containers()),
                         ("new", {}, {}))
        self.leaves_nothing_behind()

    def test_interrupted(self):
        bundle = self.bundle()
        self.moved_on()
        for stage in ("applying", "verifying"):
            self.guest.set("faults", [{"match": " up ", "do": "hang", "stage": stage}])
            calls = len(self.guest.calls())
            run = self.guest.start("restore", str(bundle))
            self.wait_for(lambda stage=stage, calls=calls: self.guest.operation().get("stage") == stage
                          and " up " in self.guest.calls()[calls:].splitlines()[-1], f"the restore to reach {stage}")
            os.kill(run.pid, signal.SIGKILL)
            run.wait()
            self.guest.set("faults", [])
            self.assertIn(f"restore was interrupted during {stage}", self.ok(self.guest.rack("recover")))
            self.serves("v2.0.0", "old", "new")
            self.settled("v2.0.0")

    def test_a_failure_in_a_fresh_instance_leaves_nothing(self):
        bundle = self.bundle()
        self.ok(self.guest.rack("remove", "--purge-data"))
        self.guest.set("broken", ["v1.0.0"])
        self.fails(self.guest.rack("restore", bundle), "failed during verifying", "the app is not installed")
        self.assertEqual(self.guest.containers(), {})
        self.assertFalse((self.guest.dir() / "data").exists())
        self.guest.set("broken", [])
        self.ok(self.guest.rack("restore", bundle))
        self.serves("v1.0.0", "old")

    def test_refused_bundles_leave_the_app_alone(self):
        good = self.bundle()
        self.moved_on()
        bad = self.guest.root / "bad.tar.zst"
        self.guest.run("docker", "stop", "labrack-mailpit-default-mailpit-1")  # so that its database stands still

        def artifact(**fields):
            return lambda meta: meta["artifacts"]["mailpit"].update(fields)

        def settings(content):
            def change(meta):
                meta["entries"]["settings.yml"] = {"type": "file", "size": len(content), "sha256":
                                                   harness.hashlib.sha256(content).hexdigest()}
            return {"replace": {"settings.yml": content}, "change": change}
        cases = [
            ("contains ../", {"extra": {"data/../../evil": b"x"}}),
            ("starts with /", {"extra": {"/evil": b"x"}}),
            ("does not belong in a bundle", {"extra": {"docker-compose.yml": b"services: {}"}}),
            ("does not belong in a bundle", {"extra": {"mailpit.service": b"[Service]"}}),
            ("is not a pinned docker.io/axllent/mailpit image", {"change": artifact(image=HOSTILE)}),
            ("is not a pinned docker.io/axllent/mailpit image", {"change": artifact(digest="")}),
            ("is not a version", {"change": lambda meta: meta.update(app_version="1 --privileged")}),
            ("is a backup of notes, not mailpit", {"change": lambda meta: meta.update(app="notes")}),
            ("bundle_schema 2", {"change": lambda meta: meta.update(bundle_schema=2)}),
            ("'privileged' is not a setting of Mailpit", settings(b'{"privileged": true}')),
            ("http_port must be a port", settings(b'{"http_port": "1:1"}'))]
        before, containers = self.live(), self.guest.containers()
        for text, options in cases:
            with self.subTest(text):
                harness.rebundled(good, bad, **options)
                done = self.fails(self.guest.rack("restore", bad, "--app", "mailpit"), text)
                self.assertIn("failed during preflight", done.stderr)
                self.assertEqual((self.live(), self.guest.containers()), (before, containers))
        self.fails(self.guest.rack("restore", self.guest.root / "none"), "no such bundle")

    def test_a_bundle_cannot_name_a_mount_the_app_does_not_have(self):
        good, bad, outside = self.bundle(), self.guest.root / "bad.tar.zst", self.guest.root / "outside"
        files = {"mounts/label": None, "mounts/label/planted": b"x"}
        for existing in (False, True):
            if existing:
                outside.mkdir()
            content = json.dumps({"label": str(outside), **self.guest.ports["default"]}).encode()

            def change(meta, content=content):
                meta["mounts"] = {"label": str(outside)}
                meta["entries"]["settings.yml"] = {"type": "file", "size": len(content), "sha256":
                                                   harness.hashlib.sha256(content).hexdigest()}
            harness.rebundled(good, bad, change=change, extra=files, replace={"settings.yml": content})
            self.fails(self.guest.rack("restore", bad), "failed during preflight",
                       "holds mounts/label, and Mailpit has no host directory label")
            self.assertEqual((outside.exists(), list(outside.glob("*"))), (existing, []))
            self.settled("v1.0.0")

    def test_map_path(self):
        harness.add_mount_app(self.guest.engine)
        library, other = self.guest.root / "library", self.guest.root / "other place, $HOME"
        library.mkdir()
        (library / "note").write_text("text")
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(library))
        self.ok(self.guest.rack("install", "--app", "notes"))
        self.ok(self.guest.rack("backup", "--include-mounts"))
        [bundle] = self.guest.bundles(app="notes")
        self.fails(self.guest.rack("restore", bundle), f"{library} is not empty; use --map-path")
        self.fails(self.guest.rack("restore", bundle, "--map-path", f"/elsewhere={other}"), "no path in the bundle")
        self.fails(self.guest.rack("restore", bundle, "--map-path", "library=other"), "two absolute paths")
        self.guest.set("faults", [{"match": "--no-start", "do": "fail"}])
        self.fails(self.guest.rack("restore", bundle, "--map-path", f"{library}={other}"), "rolled back")
        self.assertEqual(list(other.iterdir()) if other.exists() else [], [])
        self.guest.set("faults", [])
        self.ok(self.guest.rack("restore", bundle, "--map-path", f"{library}={other}"))
        self.assertEqual(((other / "note").read_text(), (library / "note").read_text()), ("text", "text"))
        [container] = self.guest.containers().values()
        self.assertEqual(container["volumes"]["/library"], str(other))

    def test_a_host_directory_that_something_else_writes_to(self):
        """Before the restore puts its files there or after it, a restore that is undone takes back only its own."""
        harness.add_mount_app(self.guest.engine)
        library, other = self.guest.root / "library", self.guest.root / "other"
        (library / "sub").mkdir(parents=True)
        for name in ("note", "sub/page"):
            (library / name).write_text("ours")
        self.guest.publish("v1.0.0")
        self.guest.settings(app="notes", library=str(library))
        self.ok(self.guest.rack("install", "--app", "notes"))
        self.ok(self.guest.rack("backup", "--include-mounts"))
        [bundle] = self.guest.bundles("manual-*", app="notes")
        engine = self.engine()
        play, prior = engine.Instance.play, self.guest.containers()

        def restored(act, early, **options):
            """Restore, with act() right before the files are put there or right after, and return what is there."""
            def played(inst, playbook, step, *args, **variables):
                if step == "place" and early:
                    act()
                result = play(inst, playbook, step, *args, **variables)
                if step == "place" and not early:
                    act()
                    raise options.get("error") or engine.Failure("forced")
                return result
            with harness.unittest.mock.patch.object(engine.Instance, "play", played):
                self.command(engine, "restore", bundle, "--map-path", f"{library}={other}",
                             inst=engine.Instance("notes", "default"))

        def theirs(*names):
            other.mkdir(exist_ok=True)
            for name in names:
                (other / name).write_text("theirs")

        def left(*names):
            self.assertEqual(sorted(str(path.relative_to(other)) for path in other.rglob("*")), sorted(names))
            self.assertEqual({(other / name).read_text() for name in names if (other / name).is_file()}, {"theirs"})
            self.assertEqual([container["volumes"]["/library"] for container in self.guest.containers().values()],
                             [str(library)])
            self.assertEqual(engine.Instance("notes", "default").state["status"], "installed")
            self.assertIsNone(engine.Instance("notes", "default").operation)
        with self.assertRaisesRegex(engine.Failure, f"{other} is not an empty directory; rolled back"):
            restored(lambda: theirs("theirs"), early=True)
        left("theirs")
        with self.assertRaisesRegex(engine.Failure, f"{other} is not empty; use --map-path"):  # and again
            restored(lambda: None, early=True)
        left("theirs")
        (other / "theirs").unlink()
        with self.assertRaisesRegex(engine.Failure, "forced; rolled back"):
            restored(lambda: theirs("theirs", "sub/theirs", "note"), early=False)
        left("theirs", "sub", "sub/theirs", "note")
        engine.shutil.rmtree(other)
        with self.assertRaises(KeyboardInterrupt):  # cut off, and undone twice, as the first time doesn't end well
            restored(lambda: theirs("theirs"), early=False, error=KeyboardInterrupt())
        self.assertTrue((other / "sub/page").exists())
        self.guest.set("faults", [{"match": " up ", "do": "fail"}])
        with self.assertRaisesRegex(engine.Failure, "recovery_failed"):
            self.command(engine, "recover", inst=engine.Instance("notes", "default"))
        self.guest.set("faults", [])
        theirs("note")
        self.command(engine, "recover", inst=engine.Instance("notes", "default"))
        left("theirs", "note")
        engine.shutil.rmtree(other)
        self.command(engine, "restore", bundle, "--map-path", f"{library}={other}",
                     inst=engine.Instance("notes", "default"))
        self.assertEqual(sorted(str(path.relative_to(other)) for path in other.rglob("*")), ["note", "sub", "sub/page"])
        self.assertNotEqual(self.guest.containers(), prior)


if __name__ == "__main__":
    harness.main()
