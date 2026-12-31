#!/usr/bin/env python3
"""`rack install` and `rack update` through the installed shim: the five stages, failures and interruptions at each."""
import json
import os
import signal

import harness

STAGES = ["preflight", "backing_up", "applying", "verifying", "committed"]
HANGS = {  # what to hold up to be sure an update is in the middle of a stage
    "preflight": {"match": "^pull", "do": "hang"},
    "applying": {"match": " up .*--no-start", "do": "hang"},
    "verifying": {"match": " up ", "do": "hang", "stage": "verifying"},
    "committed": {"match": " up ", "do": "hang", "stage": "committed"},
}


class Update(harness.GuestCase):
    def ready(self, **options):
        """An installed v1.0.0 with a message, and v2.0.0 released."""
        self.install("v1.0.0", **options)
        self.guest.send("before")
        self.guest.publish("v2.0.0", "v1.0.0")

    def test_update_through_every_stage(self):
        self.ready()
        seen, digest = [], self.guest.state()["artifacts"]["mailpit"]["digest"]
        run = self.guest.start("update", "--app-only")
        while run.poll() is None:
            operation = self.guest.operation()
            seen.append((operation.get("stage"), operation.get("backup_verified", False),
                         {c["restart"] for c in self.guest.containers().values()} if
                         operation.get("stage") == "verifying" else None))
        self.assertEqual(run.returncode, 0, self.guest.output.read_text())
        self.assertEqual(list(dict.fromkeys(stage for stage, *_ in seen if stage)), STAGES)
        self.assertTrue(all(verified for stage, verified, _ in seen if stage in STAGES[2:]))
        self.assertEqual({frozenset(policy) for stage, _, policy in seen if stage == "verifying"}, {frozenset(["no"])})
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0")
        self.assertNotEqual(self.guest.state()["artifacts"]["mailpit"]["digest"], digest)
        self.assertEqual(len(self.guest.bundles("pre-update-*")), 1)
        self.assertFalse([path for path in self.upstream.requests if "kevinorr-dev" in path])
        images = json.loads((self.guest.docker / "state.json").read_text())["images"]
        self.assertEqual(len(images), 2, "the prior image is gone")
        self.assertIn("up to date", self.ok(self.guest.rack("update", "--app-only")))
        self.assertEqual(len(self.guest.bundles()), 1)

    def test_check_changes_nothing(self):
        self.ready()
        self.upstream.releases("kevinorr-dev/labrack", [self.upstream.engine("v0.2.0")])
        self.guest.run("docker", "stop", "labrack-mailpit-default-mailpit-1")  # so that its database stands still
        before, containers = self.guest.tree(), self.guest.containers()
        done = self.ok(self.guest.rack("update", "--check"))
        self.assertRegex(done, r"^engine: v0\.1\.0 -> v0\.2\.0\napp: v1\.0\.0 \(\w{12}\) -> v2\.0\.0 \(\w{12}\)\n$")
        self.assertIn("(current)", self.ok(self.guest.rack("backup", "--check")) + "(current)")
        self.assertEqual((self.guest.tree(), self.guest.containers()), (before, containers))

    def test_resolution_failures_change_nothing(self):
        self.ready()
        state = self.guest.state()
        self.upstream.releases("axllent/mailpit", ["v1.0.0", "v2.0.0", "v3.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "docker.io/axllent/mailpit has no tag v3.0.0",
                   "failed during preflight")
        self.fails(self.guest.rack("update", "--app-only", "--check"), "has no tag v3.0.0")
        self.upstream.releases("axllent/mailpit", ["v0.9.0"])
        self.guest.publish("v0.9.0")
        self.fails(self.guest.rack("update", "--app-only"), "older than the installed v1.0.0; refusing to go back")
        self.upstream.image("v3.0.0", size=1 << 50)
        self.upstream.releases("axllent/mailpit", ["v3.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "MiB is needed")
        self.fails(self.guest.rack("update"), "kevinorr-dev/labrack/releases", "404")
        self.assertEqual(self.guest.state(), state)
        self.assertEqual(self.guest.bundles(), [])
        self.serves("v1.0.0", "before")

    def test_settings_or_secrets_that_no_update_takes(self):
        """`--check` refuses them as the update itself does, and neither changes a file or a container."""
        self.ready(secrets={"ui_auth": harness.PASSWORD})
        self.publish_engine()
        good = {name: (self.guest.dir() / name).read_text() for name in ("settings.yml", "secrets.yml")}
        ports = self.guest.ports["default"]
        self.guest.run("docker", "stop", "labrack-mailpit-default-mailpit-1")  # so that its database stands still

        def refused(name, content, text, *only):
            (self.guest.dir() / name).write_text(content)
            state, containers = self.guest.state(), self.guest.containers()
            for flags in only or (["--app-only"], ["--engine-only"], []):
                with self.subTest(content, flags=flags):
                    before = self.guest.tree()
                    done = self.fails(self.guest.rack("update", *flags, "--check"), text)
                    self.assertEqual((done.stdout, self.guest.tree()), ("", before))
                    self.assertEqual(self.guest.containers(), containers)
                    done = self.fails(self.guest.rack("update", *flags), "failed during preflight", text)
                    self.assertNotIn("no-colon", done.stdout + done.stderr)
                    self.assertEqual((self.guest.state(), self.guest.bundles(), self.guest.containers()),
                                     (state, [], containers))
            (self.guest.dir() / name).write_text(good[name])
        for name, content, text in (
                ("settings.yml", json.dumps(ports | {"http_port": 0}), "settings.yml: http_port must be a port"),
                ("settings.yml", json.dumps(ports | {"other": 1}), "'other' is not a setting of Mailpit"),
                ("settings.yml", "http_port: [", "settings.yml: not valid YAML"),
                ("secrets.yml", '{"ui_auth": "no-colon"}', "secrets.yml: ui_auth must be"),
                ("secrets.yml", '{"other": "x"}', "'other' is not a secret of Mailpit")):
            refused(name, content, text)
        # The new engine is here already, for another instance, and doesn't take what the installed one does.
        engine = harness.copy_engine(self.guest.engine.with_name("v0.2.0"))
        manifest = engine / "ansible/roles/email-testing/mailpit/apps/mailpit.yml"
        manifest.write_text(manifest.read_text().replace("  label:\n", "  title:\n"))
        refused("settings.yml", json.dumps(ports | {"label": "mine"}), "'label' is not a setting of Mailpit",
                ["--engine-only"], [])
        self.guest.run("docker", "start", "labrack-mailpit-default-mailpit-1")
        self.assertIn("v2.0.0", self.ok(self.guest.rack("update", "--app-only", "--check")))

    def test_twice_the_backup_and_images_have_to_fit(self):
        """To the byte, in `--check` and in the update itself, with and without a new engine."""
        layer = 7_000_000
        self.install("v1.0.0")
        self.guest.send("before")
        self.guest.publish("v2.0.0", "v1.0.0", size=layer)
        image = layer + self.upstream.config_size("v2.0.0")
        release = self.upstream.engine("v0.2.0")
        self.upstream.releases("kevinorr-dev/labrack", [release])
        (self.guest.dir() / "data/mail/attachment").write_bytes(b"x" * 3_000_000)
        self.guest.run("docker", "stop", "labrack-mailpit-default-mailpit-1")  # so that its database stands still
        engine = self.engine()
        data = engine.bundle.tree_size(self.guest.dir() / "data")
        self.assertGreater(data, 3_000_000)
        usage, asked = engine.shutil.disk_usage, []

        def update(free, *flags):
            """Run it with that many bytes free on the guest's disk."""
            def controlled(path):
                asked.append(path)
                return usage(path)._replace(free=free)
            with harness.unittest.mock.patch.object(engine.shutil, "disk_usage", controlled):
                self.command(engine, "update", *flags)
        before, containers = self.guest.state(), self.guest.containers()
        app, both = 2 * (data + image), 2 * (data + image + release["assets"][0]["size"])
        for need, flags in ((app, ["--app-only", "--check"]), (both, ["--check"]), (app, ["--app-only"])):
            with self.subTest(flags):
                with self.assertRaisesRegex(engine.Failure, f"{(need - 1) >> 20} MiB free, and .* MiB is needed"):
                    update(need - 1, *flags)
                self.assertEqual((self.guest.state(), self.guest.containers()), (before, containers))
                self.assertEqual(self.guest.bundles(), [])
                asked.clear()
                update(need, *flags)
                self.assertTrue(asked)
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0")

    def test_a_size_below_zero_is_no_room_on_the_disk(self):
        """A download that claims to be negative would make up for the space that the backup needs."""
        self.install("v1.0.0")
        state, wrong = self.guest.state(), "is not a number of bytes"
        self.guest.publish("v2.0.0", "v1.0.0", size=-99999)
        for flags in (["--check"], []):
            self.fails(self.guest.rack("update", "--app-only", *flags), "v2.0.0", wrong)
        release = self.upstream.engine("v0.2.0")
        release["assets"][0]["size"] = -99999
        self.upstream.releases("kevinorr-dev/labrack", [release])
        for flags in (["--check"], []):
            self.fails(self.guest.rack("update", "--engine-only", *flags), "v0.2.0", wrong)
        self.fails(self.guest.rack("install", "--app", "mailpit", "--instance", "two"), "v2.0.0", wrong)
        self.assertEqual((self.guest.state(), self.guest.dir("two").exists()), (state, False))
        self.settled("v1.0.0")

    def test_a_failed_first_install_changes_nothing(self):
        self.upstream.releases("axllent/mailpit", ["v1.0.0"])
        self.fails(self.guest.rack("install", "--app", "mailpit"), "has no tag v1.0.0")
        self.assertFalse(self.guest.dir().exists())
        self.fails(self.guest.rack("install", "--app", "nothing"), "no app nothing")
        self.guest.publish("v1.0.0")
        self.guest.settings(http_port=0)
        self.fails(self.guest.rack("install", "--app", "mailpit"), "http_port must be a port")
        self.assertFalse((self.guest.dir() / "state.json").exists())
        self.guest.set("broken", ["v1.0.0"])
        self.guest.settings()
        self.fails(self.guest.rack("install", "--app", "mailpit"), "health check", "its containers were removed")
        self.assertEqual((self.guest.containers(), self.guest.state()["status"]), ({}, "new"))
        self.guest.set("broken", [])
        self.ok(self.guest.rack("install"))
        self.serves("v1.0.0")

    def test_an_install_makes_staged_files_private(self):
        """Whoever staged them, and again when an installed app is installed again."""
        self.guest.publish("v1.0.0")
        self.guest.settings(secrets={"ui_auth": harness.PASSWORD})
        files = [self.guest.dir() / name for name in ("settings.yml", "secrets.yml")]
        content = [path.read_text() for path in files]
        for _ in range(2):
            for path in files:
                path.chmod(0o644)
            self.ok(self.guest.rack("install", "--app", "mailpit"))
            self.assertEqual([path.stat().st_mode & 0o7777 for path in files], [0o600, 0o600])
            self.assertEqual([path.read_text() for path in files], content)

    def test_an_install_gives_settings_and_secrets_to_root(self):
        engine, patch = self.engine(), harness.unittest.mock.patch.object
        self.guest.settings()  # only settings.yml, so that secrets.yml is made here
        inst, owned = engine.Instance("mailpit", "default"), []
        files = [inst.dir / "settings.yml", inst.dir / "secrets.yml"]
        for euid, expected in ((0, [(path, 0, 0) for path in files]), (1000, [])):
            with patch(engine.os, "geteuid", return_value=euid), \
                    patch(engine.os, "chown", lambda *args: owned.append(args)):
                engine.defaults_written(inst)
            self.assertEqual(owned, expected)
            self.assertEqual([path.stat().st_mode & 0o7777 for path in files], [0o600, 0o600])
            owned.clear()

    def test_prompt(self):
        self.ready()
        for answer in ("n\n", ""):
            done = self.fails(self.guest.rack("update", "--app-only", "--prompt", input=answer), "answer was not yes")
            self.assertIn("-> v2.0.0", done.stdout)
        self.settled("v1.0.0")
        self.ok(self.guest.rack("update", "--app-only", "--prompt", input="y\n"))
        self.settled("v2.0.0")

    def test_keeps_three_automatic_backups(self):
        self.ready()
        for number in range(5):
            (self.guest.dir() / f"backups/pre-update-2020010{number}T000000000000Z.tar.zst").touch()
            (self.guest.dir() / f"backups/manual-{number}.tar.zst").touch()
        self.ok(self.guest.rack("backup"))
        self.assertEqual([path.name[:19] for path in self.guest.bundles("pre-update-*")],
                         ["pre-update-20200102", "pre-update-20200103", "pre-update-20200104"])
        self.ok(self.guest.rack("update", "--app-only"))
        self.assertEqual([path.name[:16] for path in self.guest.bundles("pre-update-*")][:2],
                         ["pre-update-20200", "pre-update-20200"])
        self.assertEqual((len(self.guest.bundles("pre-update-*")), len(self.guest.bundles("manual-*"))), (3, 6))

    def test_a_manual_backup_is_never_pruned(self):
        self.ready()
        backups = self.guest.dir() / "backups"
        for number in range(3):
            (backups / f"pre-update-2020010{number}T000000000000Z.tar.zst").touch()
        names = ["pre-update-0-manual.tar.zst", "pre-update-20190101T000000000000Z-mine.tar.zst"]
        for name in names:
            self.assertIn(name, self.ok(self.guest.rack("backup", "--output", backups / name)))
            self.assertTrue((backups / name).stat().st_size)
        self.assertEqual(len(self.guest.bundles("pre-update-2020*")), 3)
        for name in ("pre-update-20190101T000000000000Z.tar.zst", "pre-restore-20190101T000000000000Z.tar.zst"):
            self.fails(self.guest.rack("backup", "--output", backups / name), "is a name for automatic backups")
            self.assertFalse((backups / name).exists())
        self.ok(self.guest.rack("update", "--app-only"))
        self.assertEqual([(backups / name).exists() for name in names], [True, True])
        self.assertEqual(len(self.guest.bundles("pre-update-*")), 3 + len(names))

    # A new engine

    def publish_engine(self, tag="v0.2.0", change=lambda tree: None):
        def marked(tree):
            template = tree / "ansible/roles/email-testing/mailpit/templates/docker-compose.yml.j2"
            template.write_text(template.read_text().replace("MP_LABEL: ", f"MP_ENGINE: {tag}\n      MP_LABEL: "))
            change(tree)
        self.upstream.releases("kevinorr-dev/labrack", ["v0.0.9", self.upstream.engine(tag, marked)])

    def deployed_by(self):
        return next(iter(self.guest.containers().values()))["environment"].get("MP_ENGINE", "v0.1.0")

    def test_engine_only(self):
        self.ready()
        def newer_shim(tree):
            shim = tree / "bin/rack"
            shim.write_text(shim.read_text().replace("SHIM_VERSION = 1 ", "SHIM_VERSION = 2 ").replace(
                "SCHEMA_VERSIONS = (1,)", "SCHEMA_VERSIONS = (1, 2)"))
        self.publish_engine(change=newer_shim)
        artifacts = self.guest.state()["artifacts"]
        self.upstream.requests.clear()
        self.ok(self.guest.rack("update", "--engine-only"))
        self.assertIn("SHIM_VERSION = 2 ", self.guest.shim.read_text())
        self.assertFalse([path for path in self.upstream.requests if "mailpit" in path])
        self.assertEqual((self.guest.state()["artifacts"], self.deployed_by()), (artifacts, "v0.2.0"))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0", engine="v0.2.0")
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.2.0"])
        self.assertIn("v2.0.0", self.ok(self.guest.rack("update", "--app-only")))
        self.settled("v2.0.0", engine="v0.2.0")

    def test_engine_and_app_together_and_back(self):
        self.ready()
        self.publish_engine()
        self.guest.set("broken", ["v2.0.0"])
        self.fails(self.guest.rack("update"), "failed during verifying", "rolled back")
        self.assertEqual(self.deployed_by(), "v0.1.0")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")
        self.guest.set("broken", [])
        self.ok(self.guest.rack("update"))
        self.assertEqual(self.deployed_by(), "v0.2.0")
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0", engine="v0.2.0")

    def test_an_engine_that_cannot_be_trusted_or_used(self):
        self.ready()
        self.publish_engine()
        self.upstream.put("/v0.2.0/labrack-v0.2.0.tar.gz", b"something else")
        self.fails(self.guest.rack("update"), "SHA-256 is", "failed during preflight")
        self.publish_engine(change=lambda tree: (tree / "ansible/engine.json").write_text('{"contract": 2}'))
        self.fails(self.guest.rack("update"), "contract 2")
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.1.0"])
        self.settled("v1.0.0")

    def test_an_engine_whose_size_is_not_what_its_release_says(self):
        """The size decides how much space the update asks for, so a wrong one ends it before anything changes."""
        self.ready()
        release = self.upstream.engine("v0.2.0")
        for size in (0, release["assets"][0]["size"] + 1):
            release["assets"][0]["size"] = size
            self.upstream.releases("kevinorr-dev/labrack", [release])
            self.fails(self.guest.rack("update"), "failed during preflight", "conflicting metadata: the content has",
                       f"its release says {size}")
            self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.1.0"])
        self.settled("v1.0.0")

    # Failures

    def fails_and_comes_back(self, stage, reason):
        self.fails(self.guest.rack("update", "--app-only"), f"failed during {stage}", reason)
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_failure_in_preflight(self):
        self.ready()
        self.guest.set("faults", [{"match": "^pull", "do": "fail"}])
        self.fails_and_comes_back("preflight", "forced failure of: pull")
        self.assertEqual(self.guest.bundles(), [])

    def test_failure_in_backing_up(self):
        self.ready()
        (self.guest.docker / "zstd-fail").touch()
        self.fails_and_comes_back("backing_up", "can't write the bundle")
        self.assertEqual(self.guest.bundles(), [])

    def test_failure_in_applying(self):
        self.ready()
        self.guest.set("faults", [{"match": "--no-start", "do": "fail"}])
        self.fails_and_comes_back("applying", "forced failure")

    def test_failure_in_verifying(self):
        self.ready()
        self.guest.set("broken", ["v2.0.0"])
        self.fails_and_comes_back("verifying", "health check")

    # Interruptions

    def interrupt(self, stage, number=signal.SIGKILL):
        """Send a signal to an update that is held up in a stage. Returns the finished process's output."""
        hold = self.guest.docker / "zstd-hang"
        if stage == "backing_up":
            hold.touch()
        else:
            self.guest.set("faults", [HANGS[stage]])
        run = self.guest.start("update", "--app-only")
        match = "up" if stage != "preflight" else "pull"
        self.wait_for(lambda: self.guest.operation().get("stage") == stage and (
            self.guest.bundles("*.part") if stage == "backing_up" else
            f" {match} " in " " + self.guest.calls().splitlines()[-1]), f"the update to reach {stage}")
        done = self.guest.rack("backup")  # another run leaves an active operation alone
        self.assertIn(f"update is running ({stage}, PID {run.pid})", done.stderr)
        os.kill(run.pid, number)
        if number != signal.SIGKILL:
            self.guest.set("faults", [])
        run.wait(timeout=90)
        self.guest.set("faults", [])
        hold.unlink(missing_ok=True)
        return run.returncode, self.guest.output.read_text()

    def interrupted(self, stage, version="v1.0.0"):
        self.ready()
        self.assertEqual(self.interrupt(stage)[0], -signal.SIGKILL)
        self.assertEqual(self.guest.operation()["stage"], stage)
        self.assertIn(f"{stage}, not finished", self.ok(self.guest.rack("status")))
        self.fails(self.guest.rack("update", "--check"), "run `rack recover` first")
        self.guest.run("docker", "fake-reboot")
        if stage in ("applying", "verifying"):
            self.assertIsNone(self.guest.app(), "a half-updated app came back by itself")
        self.assertIn(f"update was interrupted during {stage}", self.ok(self.guest.rack("recover")))
        self.serves(version, "before")
        self.settled(version)
        self.assertIn("nothing to recover", self.ok(self.guest.rack("recover")))

    def test_interrupted_in_preflight(self):
        self.interrupted("preflight")

    def test_interrupted_in_backing_up(self):
        self.interrupted("backing_up")
        self.assertEqual(self.guest.bundles(), [])

    def test_interrupted_in_applying(self):
        self.interrupted("applying")

    def test_interrupted_in_verifying(self):
        self.interrupted("verifying")

    def test_interrupted_in_committed(self):
        self.interrupted("committed", version="v2.0.0")

    def test_the_next_update_recovers_first(self):
        self.ready()
        self.interrupt("applying")
        output = self.ok(self.guest.rack("update", "--app-only"))
        self.assertIn("interrupted during applying", output)
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0")

    def test_sigterm_rolls_back_at_once(self):
        self.ready()
        code, output = self.interrupt("verifying", signal.SIGTERM)
        self.assertEqual(code, 1, output)
        self.assertIn("stopped by SIGTERM; rolled back", output)
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_recovery_failed_stops_the_app_and_can_be_retried(self):
        self.ready()
        self.guest.set("broken", ["v1.0.0", "v2.0.0"])
        done = self.fails(self.guest.rack("update", "--app-only"), "recovery_failed", "the app is stopped",
                          "its data is in")
        state = self.guest.state()
        self.assertEqual((state["status"], state["app_version"], state["pending_operation"]["stage"]),
                         ("recovery_failed", "v1.0.0", "recovery_failed"))
        self.assertIsNone(self.guest.app(), done.stdout)
        self.guest.run("docker", "fake-reboot")
        self.assertIsNone(self.guest.app())
        self.assertIn("recovery_failed, stopped", self.ok(self.guest.rack("status")))
        for command in ("update", "backup", "install"):
            self.fails(self.guest.rack(command), "recovery failed before")
        self.fails(self.guest.rack("recover"), "recovery_failed")
        self.guest.set("broken", [])
        self.assertIn("rolled back", self.ok(self.guest.rack("recover")))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_damaged_backup_is_not_restored(self):
        self.ready()
        self.interrupt("verifying")
        self.guest.bundles("pre-update-*")[0].write_bytes(b"damaged")
        self.fails(self.guest.rack("recover"), "recovery_failed", "SHA-256 is not the one recorded")
        self.assertIsNone(self.guest.app())

    # Settings

    def test_install_again_applies_settings_and_keeps_the_version(self):
        self.ready()
        label = '{{ lookup("pipe", "id") }} $HOME "quoted" \'é 😀'
        self.guest.settings(label=label, secrets={"ui_auth": harness.PASSWORD})
        self.upstream.requests.clear()
        self.ok(self.guest.rack("install"))
        self.assertEqual(self.upstream.requests, [])
        self.assertIsNone(self.guest.app(), "the password is not asked for")
        self.assertEqual(self.guest.app(password=harness.PASSWORD)["version"], "v1.0.0")
        self.guest.settings(label=label, secrets={})
        self.ok(self.guest.rack("install"))
        self.assertEqual(self.guest.app()["label"], label)
        self.serves("v1.0.0", "before")

    def test_a_reinstall_that_fails_can_be_corrected(self):
        self.ready()
        with harness.socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            self.guest.settings(http_port=other.getsockname()[1])
            self.fails(self.guest.rack("install"), "port is already allocated", "correct settings.yml")
        (self.guest.dir() / "settings.yml").write_text("http_port: bad\n")
        self.assertIn("http_port must be a port", self.ok(self.guest.rack("status")))
        self.guest.settings()
        self.ok(self.guest.rack("install"))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_failed_reinstall_after_a_failed_recovery(self):
        self.ready()
        self.guest.set("faults", [{"match": " up ", "do": "hang"}])
        run = self.guest.start("install", "--app", "mailpit")
        self.wait_for(lambda: " up " in self.guest.calls().splitlines()[-1], "the install to reach docker")
        os.kill(run.pid, signal.SIGKILL)
        run.wait()
        self.guest.set("faults", [{"match": " up ", "do": "fail"}])
        self.fails(self.guest.rack("recover"), "recovery_failed")
        failed = self.guest.state()
        self.fails(self.guest.rack("install"), "forced failure", "run `rack recover`")
        self.assertEqual(self.guest.state(), failed)
        self.guest.set("faults", [])
        self.ok(self.guest.rack("recover"))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_two_instances_live_side_by_side(self):
        self.ready()
        self.guest.settings("two", label="second")
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", "two"))
        self.guest.send("only in two", "two")
        self.assertEqual((self.guest.app("two")["version"], self.guest.app("two")["messages"]),
                         ("v2.0.0", ["only in two"]))
        self.serves("v1.0.0", "before")
        self.fails(self.guest.rack("update"), "mailpit/default, mailpit/two")
        lines = [json.loads(line) for line in self.ok(self.guest.rack("status", "--json")).splitlines()]
        self.assertEqual([(line["instance"], line["app_version"], line["running"], line["ports"]["http"]["port"])
                          for line in lines],
                         [("default", "v1.0.0", True, self.guest.ports["default"]["http_port"]),
                          ("two", "v2.0.0", True, self.guest.ports["two"]["http_port"])])
        self.ok(self.guest.rack("remove", "--app", "mailpit", "--instance", "two", "--purge-data"))
        self.serves("v1.0.0", "before")


if __name__ == "__main__":
    harness.main()
