"""`rack install` and `rack update`: the five stages, failures and interruptions at each, engines and settings."""
import json
import os
import shutil
from unittest.mock import patch

from fake.zstd import fail as zstd_fails
from labrack import Failure, backups, bundle
from unit import guest
from unit.guest import fail, kill, terminate

STAGES = ["preflight", "backing_up", "applying", "verifying", "committed"]
# What a test makes go wrong to be sure that an update is in the middle of a stage: the engine's call to Docker.
CALLS = {"preflight": "^pull", "applying": "^up .*--no-start", "verifying": "^up", "committed": "^up"}


class Update(guest.GuestCase):
    def ready(self, **options):
        """An installed v1.0.0 with a message, and v2.0.0 released."""
        self.install("v1.0.0", **options)
        self.guest.send("before")
        self.guest.publish("v2.0.0", "v1.0.0")

    def test_update_through_every_stage(self):
        self.ready()
        seen, digest = [], self.guest.state()["artifacts"]["mailpit"]["digest"]

        def look():
            operation = self.guest.operation()
            seen.append((operation["stage"], operation.get("backup_verified", False),
                         self.guest.container()["restart"], self.guest.container()["running"]))
        self.guest.ansible.before = dict.fromkeys(("resolve", "pull", "backup", "apply", "verify", "commit"), look)
        self.guest.ansible.after = {"verify": look}
        self.ok(self.guest.rack("update", "--app-only"))
        self.assertEqual(seen, [
            ("preflight", False, "unless-stopped", True), ("preflight", False, "unless-stopped", True),
            ("backing_up", False, "unless-stopped", False), ("applying", True, "unless-stopped", False),
            ("verifying", True, "no", False), ("verifying", True, "no", True), ("committed", True, "no", True)])
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0")
        self.assertNotEqual(self.guest.state()["artifacts"]["mailpit"]["digest"], digest)
        self.assertEqual(len(self.guest.bundles("pre-update-*")), 1)
        self.assertFalse([path for path in self.web.requests if "kevinorr-dev" in path])
        self.assertEqual(len(self.docker.images), 2, "the prior image is gone")
        self.assertIn("up to date", self.ok(self.guest.rack("update", "--app-only")))
        self.assertEqual(len(self.guest.bundles()), 1)

    def test_check_changes_nothing(self):
        self.ready()
        self.guest.publish_engine()
        before, containers = self.guest.tree(), self.guest.containers()
        done = self.ok(self.guest.rack("update", "--check"))
        self.assertRegex(done, r"^engine: v0\.1\.0 -> v0\.2\.0\napp: v1\.0\.0 \(\w{12}\) -> v2\.0\.0 \(\w{12}\)\n$")
        self.ok(self.guest.rack("backup", "--check"))
        self.assertEqual((self.guest.tree(), self.guest.containers()), (before, containers))

    def test_resolution_failures_change_nothing(self):
        self.ready()
        state = self.guest.state()
        self.web.releases("axllent/mailpit", ["v1.0.0", "v2.0.0", "v3.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "docker.io/axllent/mailpit has no tag v3.0.0",
                   "failed during preflight")
        self.fails(self.guest.rack("update", "--app-only", "--check"), "has no tag v3.0.0")
        self.web.releases("axllent/mailpit", ["v0.9.0"])
        self.guest.publish("v0.9.0")
        self.fails(self.guest.rack("update", "--app-only"), "older than the installed v1.0.0; refusing to go back")
        self.web.image("v3.0.0", size=1 << 50)
        self.web.releases("axllent/mailpit", ["v3.0.0"])
        self.fails(self.guest.rack("update", "--app-only"), "MiB is needed")
        self.fails(self.guest.rack("update"), "kevinorr-dev/labrack/releases", "404")
        self.assertEqual(self.guest.state(), state)
        self.assertEqual(self.guest.bundles(), [])
        self.serves("v1.0.0", "before")

    def test_settings_or_secrets_that_no_update_takes(self):
        """`--check` refuses them as the update itself does, and neither changes a file or a container."""
        self.ready(secrets={"ui_auth": guest.PASSWORD})
        self.guest.publish_engine()
        good = {name: (self.guest.dir() / name).read_text() for name in ("settings.yml", "secrets.yml")}
        ports = self.guest.ports["default"]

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
        engine = guest.copy_engine(self.guest.engine.with_name("v0.2.0"))
        manifest = engine / "ansible/roles/email-testing/mailpit/apps/mailpit.yml"
        manifest.write_text(manifest.read_text().replace("  label:\n", "  title:\n"))
        refused("settings.yml", json.dumps(ports | {"label": "mine"}), "'label' is not a setting of Mailpit",
                ["--engine-only"], [])
        self.assertIn("v2.0.0", self.ok(self.guest.rack("update", "--app-only", "--check")))

    def test_twice_the_backup_and_images_have_to_fit(self):
        """To the byte, in `--check` and in the update itself, with and without a new engine."""
        layer = 7_000_000
        self.install("v1.0.0")
        self.guest.send("before")
        self.guest.publish("v2.0.0", "v1.0.0", size=layer)
        image = layer + self.web.config_size("v2.0.0")
        release = self.guest.publish_engine()
        (self.guest.dir() / "data/mail/attachment").write_bytes(b"x" * 3_000_000)
        data = bundle.tree_size(self.guest.dir() / "data")
        self.assertGreater(data, 3_000_000)
        usage, asked = shutil.disk_usage, []

        def update(free, *flags):
            """Run it with that many bytes free on the guest's disk."""
            def controlled(path):
                asked.append(path)
                return usage(path)._replace(free=free)
            with patch.object(shutil, "disk_usage", controlled):
                self.command("update", *flags)
        before, containers = self.guest.state(), self.guest.containers()
        app, both = 2 * (data + image), 2 * (data + image + release["assets"][0]["size"])
        for need, flags in ((app, ["--app-only", "--check"]), (both, ["--check"]), (app, ["--app-only"])):
            with self.subTest(flags):
                with self.assertRaisesRegex(Failure, f"{(need - 1) >> 20} MiB free, and .* MiB is needed"):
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
        release = self.guest.publish_engine()
        release["assets"][0]["size"] = -99999
        self.web.releases("kevinorr-dev/labrack", [release])
        for flags in (["--check"], []):
            self.fails(self.guest.rack("update", "--engine-only", *flags), "v0.2.0", wrong)
        self.fails(self.guest.rack("install", "--app", "mailpit", "--instance", "two"), "v2.0.0", wrong)
        self.assertEqual((self.guest.state(), self.guest.dir("two").exists()), (state, False))
        self.settled("v1.0.0")

    def test_a_failed_first_install_changes_nothing(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        self.fails(self.guest.rack("install", "--app", "mailpit"), "has no tag v1.0.0")
        self.assertFalse(self.guest.dir().exists())
        self.fails(self.guest.rack("install", "--app", "nothing"), "no app nothing")
        self.guest.publish("v1.0.0")
        self.guest.settings(http_port=0)
        self.fails(self.guest.rack("install", "--app", "mailpit"), "http_port must be a port")
        self.assertFalse((self.guest.dir() / "state.json").exists())
        self.docker.broken = ["v1.0.0"]
        self.guest.settings()
        self.fails(self.guest.rack("install", "--app", "mailpit"), "health check", "its containers were removed")
        self.assertEqual((self.guest.containers(), self.guest.state()["status"]), ({}, "new"))
        self.docker.broken = []
        self.ok(self.guest.rack("install"))
        self.serves("v1.0.0")

    def test_a_first_install_cut_off_while_docker_was_installed(self):
        for how in (kill, terminate):
            with self.subTest(how.__name__):
                self.start_over()
                self.guest.publish("v1.0.0")
                self.guest.settings()

                def cut_off():
                    self.docker.works = False
                    how()
                self.guest.ansible.before["deploy"] = cut_off
                if how is kill:
                    self.killed("install", "--app", "mailpit")
                    self.assertIn("its containers were removed", self.ok(self.guest.rack("recover")))
                else:
                    self.fails(self.guest.rack("install", "--app", "mailpit"), "its containers were removed")
                    self.guest.ansible.before = {}
                self.ok(self.guest.rack("install"))
                self.serves("v1.0.0")

    def test_an_install_makes_staged_files_private(self):
        """Whoever staged them, and again when an installed app is installed again."""
        self.guest.publish("v1.0.0")
        self.guest.settings(secrets={"ui_auth": guest.PASSWORD})
        files = [self.guest.dir() / name for name in ("settings.yml", "secrets.yml")]
        content = [path.read_text() for path in files]
        for _ in range(2):
            for path in files:
                path.chmod(0o644)
            self.ok(self.guest.rack("install", "--app", "mailpit"))
            self.assertEqual([path.stat().st_mode & 0o7777 for path in files], [0o600, 0o600])
            self.assertEqual([path.read_text() for path in files], content)

    def test_an_install_gives_settings_and_secrets_to_root(self):
        self.guest.settings()  # only settings.yml, so that secrets.yml is made here
        inst, owned = self.guest.instance(), []
        files = [inst.dir / "settings.yml", inst.dir / "secrets.yml"]
        for euid, expected in ((0, [(path, 0, 0) for path in files]), (1000, [])):
            with patch.object(os, "geteuid", return_value=euid), \
                    patch.object(os, "chown", lambda *args: owned.append(args)):
                backups.defaults_written(inst)
            self.assertEqual(owned, expected)
            self.assertEqual([path.stat().st_mode & 0o7777 for path in files], [0o600, 0o600])
            owned.clear()

    def test_prompt(self):
        self.ready()
        for answer in ("n\n", ""):
            done = self.fails(self.guest.rack("update", "--app-only", "--prompt", stdin=answer), "answer was not yes")
            self.assertIn("-> v2.0.0", done.stdout)
        self.settled("v1.0.0")
        self.ok(self.guest.rack("update", "--app-only", "--prompt", stdin="y\n"))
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

    def marked(self, change=lambda tree: None, tag="v0.2.0"):
        """A change to a new engine by which its deployments can be told from those of the prior one."""
        def both(tree):
            template = tree / guest.MAILPIT / "templates/docker-compose.yml.j2"
            template.write_text(template.read_text().replace("MP_LABEL: ", f"MP_ENGINE: {tag}\n      MP_LABEL: "))
            change(tree)
        return both

    def deployed_by(self):
        return self.guest.container()["environment"].get("MP_ENGINE", "v0.1.0")

    def test_engine_only(self):
        self.ready()
        def newer_shim(tree):
            shim = tree / "bin/rack"
            shim.write_text(shim.read_text().replace("SHIM_VERSION = 1 ", "SHIM_VERSION = 2 ").replace(
                "SCHEMA_VERSIONS = (1,)", "SCHEMA_VERSIONS = (1, 2)"))
        self.guest.publish_engine(change=self.marked(newer_shim))
        artifacts = self.guest.state()["artifacts"]
        self.web.requests.clear()
        applied = []
        self.guest.ansible.after = {"apply": lambda: applied.append(self.deployed_by())}
        self.ok(self.guest.rack("update", "--engine-only"))
        self.assertEqual(applied, ["v0.2.0"], "the new engine's role is not what is verified")
        self.assertIn("SHIM_VERSION = 2 ", self.guest.shim.read_text())
        self.assertFalse([path for path in self.web.requests if "mailpit" in path])
        self.assertEqual((self.guest.state()["artifacts"], self.deployed_by()), (artifacts, "v0.2.0"))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0", engine="v0.2.0")
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.2.0"])
        self.assertIn("v2.0.0", self.ok(self.guest.rack("update", "--app-only")))
        self.settled("v2.0.0", engine="v0.2.0")

    def test_engine_and_app_together_and_back(self):
        self.ready()
        self.guest.publish_engine(change=self.marked())
        self.docker.broken = ["v2.0.0"]
        self.fails(self.guest.rack("update"), "failed during verifying", "rolled back")
        self.assertEqual(self.deployed_by(), "v0.1.0")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")
        self.docker.broken = []
        self.ok(self.guest.rack("update"))
        self.assertEqual(self.deployed_by(), "v0.2.0")
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0", engine="v0.2.0")

    def test_update_without_production_engine_release(self):
        self.start_over("v0.1.0-rc.2")
        self.ready()
        self.web.releases("kevinorr-dev/labrack", [
            {"tag_name": "v0.1.0-rc.1", "prerelease": True},
            {"tag_name": "v0.1.0-rc.2", "prerelease": True},
        ])
        before, containers = self.guest.tree(), self.guest.containers()
        checked = self.ok(self.guest.rack("update", "--check"))
        self.assertRegex(
            checked,
            r"^engine: v0\.1\.0-rc\.2 \(kept: no production release\)\n"
            r"app: v1\.0\.0 \(\w{12}\) -> v2\.0\.0 \(\w{12}\)\n$",
        )
        self.assertEqual((self.guest.tree(), self.guest.containers()), (before, containers))
        state = self.guest.state()
        engine_only = self.ok(self.guest.rack("update", "--engine-only"))
        self.assertIn("engine: v0.1.0-rc.2 (kept: no production release)", engine_only)
        self.assertIn("up to date", engine_only)
        self.assertEqual((self.guest.state(), self.guest.bundles(), self.guest.containers()), (state, [], containers))
        self.serves("v1.0.0", "before")
        updated = self.ok(self.guest.rack("update"))
        self.assertIn("engine: v0.1.0-rc.2 (kept: no production release)", updated)
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0", engine="v0.1.0-rc.2")
        self.assertEqual(len(self.guest.bundles("pre-update-*")), 1)
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.1.0-rc.2"])

    def test_update_moves_rc_engine_to_production_release(self):
        self.start_over("v0.1.0-rc.2")
        self.ready()
        release = self.guest.publish_engine("v0.1.0", change=self.marked(tag="v0.1.0"))
        self.web.releases("kevinorr-dev/labrack", [{"tag_name": "v0.1.0-rc.2", "prerelease": True}, release])
        checked = self.ok(self.guest.rack("update", "--check"))
        self.assertIn("engine: v0.1.0-rc.2 -> v0.1.0", checked)
        updated = self.ok(self.guest.rack("update"))
        self.assertIn("engine: v0.1.0-rc.2 -> v0.1.0", updated)
        self.assertEqual(self.deployed_by(), "v0.1.0")
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0", engine="v0.1.0")
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.1.0"])

    def test_update_fails_when_engine_release_list_is_unreadable_or_malformed(self):
        self.start_over("v0.1.0-rc.2")
        self.ready()
        state, containers = self.guest.state(), self.guest.containers()
        path = "/repos/kevinorr-dev/labrack/releases?per_page=100"
        cases = (
            ("missing", None, 404, "404"),
            ("server error", b"oops", 500, "HTTP 500"),
            ("not json", b"<html>", 200, "not JSON"),
            ("not a list", {}, 200, "expected a list of releases"),
            ("missing fields", [{"tag_name": "v0.1.0-rc.2", "draft": None}], 200,
             "lacks tag_name, draft or prerelease"),
        )
        for label, body, status, text in cases:
            with self.subTest(label):
                if body is None:
                    self.web.answers.pop(path, None)
                else:
                    self.web.put(path, body, status)
                for flags in (["--check"], []):
                    self.fails(self.guest.rack("update", *flags), text)
                self.assertEqual((self.guest.state(), self.guest.bundles(), self.guest.containers()),
                                 (state, [], containers))
                self.serves("v1.0.0", "before")

    def test_an_engine_that_cannot_be_trusted_or_used(self):
        self.ready()
        self.guest.publish_engine()
        self.web.put("/v0.2.0/labrack-v0.2.0.tar.gz", b"something else")
        self.fails(self.guest.rack("update"), "SHA-256 is", "failed during preflight")
        self.guest.publish_engine(change=lambda tree: (tree / "ansible/engine.json").write_text('{"contract": 2}'))
        self.fails(self.guest.rack("update"), "contract 2")
        self.assertEqual([path.name for path in self.guest.engine.parent.iterdir()], ["v0.1.0"])
        self.settled("v1.0.0")

    def test_an_engine_whose_size_is_not_what_its_release_says(self):
        """The size decides how much space the update asks for, so a wrong one ends it before anything changes."""
        self.ready()
        release = self.guest.publish_engine()
        for size in (0, release["assets"][0]["size"] + 1):
            release["assets"][0]["size"] = size
            self.web.releases("kevinorr-dev/labrack", [release])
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
        self.faults("^pull", fail)
        self.fails_and_comes_back("preflight", "forced failure of: pull")
        self.assertEqual(self.guest.bundles(), [])

    def test_failure_in_backing_up(self):
        self.ready()
        self.guest.zstd.act = zstd_fails
        self.fails_and_comes_back("backing_up", "can't write the bundle")
        self.assertEqual(self.guest.bundles(), [])

    def test_failure_in_applying(self):
        self.ready()
        self.faults("--no-start", fail)
        self.fails_and_comes_back("applying", "forced failure")

    def test_failure_in_verifying(self):
        self.ready()
        self.docker.broken = ["v2.0.0"]
        self.fails_and_comes_back("verifying", "health check")

    # Interruptions

    def interrupt(self, stage, how=kill):
        """Make an update go wrong in the middle of a stage: by default, kill it there."""
        if stage == "backing_up":
            self.guest.zstd.act = how
        else:
            self.faults(CALLS[stage], how, stage)
        if how is kill:
            return self.killed("update", "--app-only")
        return self.guest.rack("update", "--app-only")

    def test_interrupted_in_every_stage(self):
        for stage in STAGES:
            with self.subTest(stage):
                self.start_over()
                self.ready()
                self.interrupt(stage)
                self.assertEqual(self.guest.operation()["stage"], stage)
                self.assertIn(f"{stage}, not finished", self.ok(self.guest.rack("status")))
                self.fails(self.guest.rack("update", "--check"), "run `rack recover` first")
                self.docker.reboot()
                if stage in ("applying", "verifying"):
                    self.assertIsNone(self.guest.app(), "a half-updated app came back by itself")
                self.assertIn(f"update was interrupted during {stage}", self.ok(self.guest.rack("recover")))
                version = "v2.0.0" if stage == "committed" else "v1.0.0"
                self.serves(version, "before")
                self.settled(version)
                self.assertEqual(len(self.guest.bundles()), 0 if stage in STAGES[:2] else 1)
                self.assertIn("nothing to recover", self.ok(self.guest.rack("recover")))

    def test_another_run_leaves_an_active_operation_alone(self):
        """A run that is alive owns its operation: here a process that is there as long as this machine is."""
        self.ready()
        self.interrupt("applying")
        state = self.guest.state()
        state["pending_operation"]["owner"] |= {"pid": 1, "started": 7}
        (self.guest.dir() / "state.json").write_text(json.dumps(state))
        started = lambda pid: 7 if pid == 1 else None  # noqa: E731
        with patch.object(guest.state, "_started", started):
            for command in ("update", "backup", "install", "remove", "recover"):
                self.fails(self.guest.rack(command), "update is running (applying, PID 1)")
            self.assertIn("applying, in progress", self.ok(self.guest.rack("status")))
        self.assertEqual(self.guest.state(), state)
        self.assertIn("rolled back", self.ok(self.guest.rack("recover")))

    def test_the_next_update_recovers_first(self):
        self.ready()
        self.interrupt("applying")
        output = self.ok(self.guest.rack("update", "--app-only"))
        self.assertIn("interrupted during applying", output)
        self.serves("v2.0.0", "before")
        self.settled("v2.0.0")

    def test_sigterm_rolls_back_at_once(self):
        self.ready()
        self.fails(self.interrupt("verifying", terminate), "stopped by SIGTERM; rolled back")
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_recovery_failed_stops_the_app_and_can_be_retried(self):
        self.ready()
        self.docker.broken = ["v1.0.0", "v2.0.0"]
        done = self.fails(self.guest.rack("update", "--app-only"), "recovery_failed", "the app is stopped",
                          "its data is in")
        state = self.guest.state()
        self.assertEqual((state["status"], state["app_version"], state["pending_operation"]["stage"]),
                         ("recovery_failed", "v1.0.0", "recovery_failed"))
        self.assertIsNone(self.guest.app(), done.stdout)
        self.docker.reboot()
        self.assertIsNone(self.guest.app())
        self.assertIn("recovery_failed, stopped", self.ok(self.guest.rack("status")))
        for command in ("update", "backup", "install"):
            self.fails(self.guest.rack(command), "recovery failed before")
        self.fails(self.guest.rack("recover"), "recovery_failed")
        self.docker.broken = []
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
        self.guest.settings(label=label, secrets={"ui_auth": guest.PASSWORD})
        self.web.requests.clear()
        self.ok(self.guest.rack("install"))
        self.assertEqual(self.web.requests, [])
        self.assertIsNone(self.guest.app(), "the password is not asked for")
        self.assertEqual(self.guest.app(password=guest.PASSWORD)["version"], "v1.0.0")
        self.guest.settings(label=label, secrets={})
        self.ok(self.guest.rack("install"))
        self.assertEqual(self.guest.app()["label"], label)
        self.serves("v1.0.0", "before")

    def test_a_reinstall_that_fails_can_be_corrected(self):
        self.ready()
        self.docker.containers["other"] = {"project": "other", "running": True, "ports": ["9"]}
        self.guest.settings(http_port=9)
        self.fails(self.guest.rack("install"), "port is already allocated", "correct settings.yml")
        del self.docker.containers["other"]
        (self.guest.dir() / "settings.yml").write_text("http_port: bad\n")
        self.assertIn("http_port must be a port", self.ok(self.guest.rack("status")))
        self.guest.settings()
        self.ok(self.guest.rack("install"))
        self.serves("v1.0.0", "before")
        self.settled("v1.0.0")

    def test_a_failed_reinstall_after_a_failed_recovery(self):
        self.ready()
        self.faults("^up", kill)
        self.killed("install", "--app", "mailpit")
        self.faults("^up", fail)
        self.fails(self.guest.rack("recover"), "recovery_failed")
        failed = self.guest.state()
        self.fails(self.guest.rack("install"), "forced failure", "run `rack recover`")
        self.assertEqual(self.guest.state(), failed)
        self.docker.faults = []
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
