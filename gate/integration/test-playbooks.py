"""Every playbook with the real Ansible, through the installed `rack`: its normal path and its likeliest failure.

They all run once, on one guest, and the tests look at what they left. Each story is an instance of its own, so stories
can run side by side. What the engine decides, and every other failure, is tested in gate/unit/.
"""
import json
import os
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor

from integration import harness
from unit.guest import add_mount_app

STAGES = [f"update: {stage}" for stage in ("backing_up", "applying", "verifying", "committed")]


class Playbooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.guest = harness.Guest()
        cls.addClassCleanup(cls.guest.close)
        cls.done, cls.seen = {}, {}
        add_mount_app(cls.guest.engine)
        cls.guest.set("broken", ["labrack-mailpit-refused v1.0.0", "labrack-mailpit-undone v2.0.0"])
        cls.guest.publish("v1.0.0")
        for name in ("refused", "updated", "undone"):
            cls.guest.settings(name, secrets={"ui_auth": harness.PASSWORD}, label="{{ 1 + 1 }} $HOME é")
        cls.library, cls.elsewhere = cls.guest.root / "library, $x", cls.guest.root / "elsewhere"
        cls.library.mkdir()
        (cls.library / "note").write_text("text")
        cls.guest.settings("moved", app="notes", library=str(cls.library))
        cls.guest.unfinished.touch()
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            installs = [pool.submit(cls.rack, "install", name, app=app) for name, app in (
                ("refused", "mailpit"), ("updated", "mailpit"), ("undone", "mailpit"), ("moved", "notes"))]
            for install in installs:
                install.result()
            cls.guest.publish("v2.0.0", "v1.0.0")
            cls.guest.upstream.releases("kevinorr-dev/labrack", [{"tag_name": "v0.1.0-rc.1", "prerelease": True}])
            for story in [pool.submit(story) for story in (cls.update, cls.undo, cls.move)]:
                story.result()

    @classmethod
    def rack(cls, verb, name, *args, key=None, **options):
        cls.done[key or f"{verb} {name}"] = done = cls.guest.rack(verb, name, *args, **options)
        return done

    @classmethod
    def update(cls):
        cls.guest.send("before", "updated")
        cls.rack("update", "updated")
        cls.seen["updated"] = cls.guest.app("updated", harness.PASSWORD)
        with open("/dev/full", "w") as full:
            cls.rack("remove", "updated", stdout=full)
            cls.rack("status", "updated", stdout=full)

    @classmethod
    def undo(cls):
        cls.guest.send("before", "undone")
        cls.rack("update", "undone", "--app-only")
        cls.seen["undone"] = cls.guest.app("undone", harness.PASSWORD)
        (cls.guest.dir("undone") / "data/mail/link").symlink_to("/etc/passwd")
        cls.rack("backup", "undone")

    @classmethod
    def move(cls):
        bundle, bad = cls.guest.root / "it's $HOME, {{ 1 }}.tar.zst", cls.guest.root / "bad.tar.zst"
        cls.guest.send("before", "moved")
        cls.rack("backup", "moved", "--include-mounts", "--output", bundle, app="notes")
        bad.write_bytes(bundle.read_bytes()[:-9])
        cls.guest.send("after", "moved")
        cls.rack("restore", "moved", bad, app="notes", key="restore damaged")
        cls.seen["damaged"] = cls.guest.app("moved")
        cls.rack("restore", "moved", bundle, "--map-path", f"{cls.library}={cls.elsewhere}", app="notes")
        cls.seen["moved"] = cls.guest.app("moved")
        cls.guest.set("faults", [{"match": "^rm", "do": "fail"}])
        cls.rack("remove", "moved", app="notes")

    def ok(self, key):
        self.assertEqual(self.done[key].returncode, 0, self.done[key].stdout + self.done[key].stderr)
        return self.done[key].stdout

    def fails(self, key, *texts):
        self.assertEqual(self.done[key].returncode, 1, self.done[key])
        for text in texts:
            self.assertIn(text, self.done[key].stderr)

    def test_install(self):
        for name in ("updated", "undone", "moved"):
            self.assertIn("installed v1.0.0", self.ok(f"install {name}"))
        self.assertFalse(self.guest.unfinished.exists())  # an earlier installation of Docker had been cut off

    def test_install_of_an_app_that_does_not_work(self):
        self.fails("install refused", "failed during applying", "Wait for the app's health check",
                   "its containers were removed")
        self.assertEqual((self.guest.containers("labrack-mailpit-refused"), self.guest.state("refused")["status"]),
                         ([], "new"))

    def test_update(self):
        output = self.ok("update updated")
        self.assertIn("kept: no production release", output)
        at = [output.index(stage) for stage in STAGES]
        self.assertEqual(at, sorted(at))
        self.assertEqual(self.seen["updated"], {"version": "v2.0.0", "label": "{{ 1 + 1 }} $HOME é",
                                                "messages": ["before"]})

    def test_update_to_a_version_that_does_not_work(self):
        self.fails("update undone", "failed during verifying", "Wait for the app's health check", "rolled back")
        self.assertEqual((self.seen["undone"]["version"], self.seen["undone"]["messages"]), ("v1.0.0", ["before"]))
        [container] = self.guest.containers("labrack-mailpit-undone")
        self.assertEqual((container["restart"], self.guest.state("undone")["app_version"]),
                         ("unless-stopped", "v1.0.0"))

    def test_backup_of_data_that_no_restore_would_take(self):
        self.fails("backup undone", "outside the bundle", "backup abandoned")
        self.assertEqual([path.name[:11] for path in (self.guest.dir("undone") / "backups").iterdir()], ["pre-update-"])

    def test_restore_of_a_live_backup(self):
        self.ok("backup moved")
        self.ok("restore moved")
        self.assertEqual(self.seen["moved"]["messages"], ["before"])
        self.assertEqual([(top / "note").read_text() for top in (self.library, self.elsewhere)], ["text", "text"])
        [container] = self.guest.containers("labrack-notes-moved")
        self.assertEqual((container["restart"], container["volumes"]["/library"]),
                         ("unless-stopped", str(self.elsewhere)))

    def test_restore_of_a_damaged_bundle(self):
        self.fails("restore damaged", "failed during preflight", "can't read the bundle")
        self.assertEqual(self.seen["damaged"]["messages"], ["before", "after"])

    def test_remove_whose_output_cannot_be_written(self):
        """Ansible stops when it can't print, and a removal can only be finished."""
        for key in ("remove updated", "status updated"):
            self.fails(key, "the command ended, but its output could not be written")
        self.assertEqual((self.guest.containers("labrack-mailpit-updated"), self.guest.state("updated")["status"]),
                         ([], "removed"))
        self.assertTrue((self.guest.dir("updated") / "data/mail/mailpit.db").exists())

    def test_remove_that_docker_refuses(self):
        self.fails("remove moved", "Remove the app's containers", "forced failure")
        self.assertEqual(self.guest.state("moved", "notes")["status"], "installed")

    def test_an_engine_hands_a_command_to_the_one_that_the_instance_belongs_to(self):
        shutil.copytree(self.guest.engine, self.guest.engine.with_name("v0.2.0"))
        file = self.guest.dir("refused") / "state.json"
        file.write_text(json.dumps(self.guest.state("refused") | {"engine_release": "v0.2.0"}))
        done = self.guest.run(self.guest.engine / "bin/rack-engine", "status", "--app", "mailpit", "--instance",
                              "refused")
        self.assertIn("engine v0.2.0", done.stdout, done.stderr)

    def test_no_secret_is_printed_or_logged(self):
        logs = self.guest.logs()
        self.assertGreater(len(logs), 10)
        text = "".join([path.read_text() for path in logs]
                       + [(done.stdout or "") + done.stderr for done in self.done.values()])
        for form in (harness.PASSWORD, json.dumps(harness.PASSWORD)[1:-1]):
            self.assertNotIn(form, text)
        self.assertEqual({path.stat().st_mode & 0o777 for path in logs}, {0o600})
