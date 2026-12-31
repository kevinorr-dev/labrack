"""resume, update, backup and remove, on guests that already have Mailpit."""
import io
import stat
import sys
from unittest.mock import patch

from fake.proxmox import Proxmox, app
from fake.ssh import SSH
from node import Failure, Output, caller, places, worker
from unit.cluster import Case

HOST = ("--pve-host", "one")
DESTROY = ("remove", "--vmid", "100", "--destroy-guest")


class Operate(Case):
    def setUp(self):
        super().setUp()
        self.guest, self.other = self.cluster.add(100), self.cluster.add(200, tags="_+lab")
        self.pve = Proxmox(self.cluster, "one")
        self.app = self.guest.apps["mailpit", "default"]

    def kept(self):
        return sorted((self.dir / "home" / caller.KEPT).glob("*"))

    def begin(self, *words):
        """Something started that nobody watches."""
        worker.start(self.pve, 100, [*words, "--app", "mailpit", "--instance", "default"], {})

    def test_settings_for_a_new_guest_are_no_matter_here(self):
        file = ("LABRACK_NAME=n\nLABRACK_TARGET=docker-lxc\nLABRACK_STORAGE=s\nLABRACK_BRIDGE=vmbr1\nLABRACK_VLAN=5\n"
                "LABRACK_IP=dhcp\nLABRACK_RESTORE=/no/file\n")
        for command in (["resume"], ["update"], ["backup", "--output", str(self.dir / "b")], ["remove"]):
            with self.subTest(command):
                self.labrack(*command, "--vmid", "100", *HOST, file=file)

    # resume

    def test_resume_follows_what_runs(self):
        self.begin("update")
        said = self.labrack("resume", "--vmid", "100")
        self.assertIn("rack: update ended", said)
        self.assertEqual(self.guest.ran, ["update --app mailpit --instance default"])
        self.assertIn("nothing was left", self.labrack("resume", "--vmid", "100"))
        self.assertEqual(len(self.guest.ran), 1)

    def test_nothing_else_starts_while_rack_works(self):
        self.begin("update")
        for command in (["update"], ["backup", "--output", str(self.dir / "b")], ["remove"],
                        ["remove", "--destroy-guest"]):
            with self.subTest(command):
                self.refuses("still busy; .*labrack resume", *command, "--vmid", "100")
        with patch.object(worker, "require_idle"):  # one that was started just after the look
            self.assertRaisesRegex(Failure, "already loaded", self.begin, "backup")

    def test_two_watchers_both_learn_the_outcome(self):
        self.guest.goes_wrong["update"] = 3
        self.begin("update")
        unit = worker.state(self.pve, 100)
        self.assertEqual([worker.follow(self.pve, 100, unit) for _ in range(2)], [3, 3])
        self.begin("recover")  # and not something about a later one
        self.assertEqual(worker.follow(self.pve, 100, unit), 3)

    def test_resume_recovers_what_was_cut_off(self):
        self.guest.goes_wrong["update"] = None
        self.assertRaisesRegex(Failure, "cut off .*labrack resume --vmid 100", self.labrack, "update", "--vmid", "100")
        self.guest.running = False
        self.labrack("resume", "--vmid", "100")
        self.assertEqual(self.guest.ran[1:], ["recover --app mailpit --instance default"])
        self.assertIsNone(self.app["pending_operation"])

    def test_resume_says_how_something_ended_that_nobody_watched(self):
        for code in (0, 1):
            with self.subTest(code):
                self.guest.goes_wrong["update"] = code
                self.begin("update")
                self.pve.finish(self.guest)
                if code:
                    self.assertRaisesRegex(Failure, "exit code 1; nothing is left", self.labrack, "resume", "--vmid",
                                           "100")
                else:
                    self.assertIn("ended while nobody watched", self.labrack("resume", "--vmid", "100"))

    def test_resume_leaves_an_operation_that_someone_runs_by_hand(self):
        self.app["pending_operation"] = {"kind": "update", "stage": "applying", "active": True}
        self.refuses("by hand", "resume", "--vmid", "100")

    def test_a_guest_that_was_never_set_up(self):
        empty = self.cluster.add(101, version=None)
        empty.goes_wrong["find"] = 1
        self.refuses("could not say", "remove", "--vmid", "101", "--destroy-guest")
        del empty.goes_wrong["find"]
        self.refuses("never set up; .*--destroy-guest", "resume", "--vmid", "101")
        self.labrack("remove", "--vmid", "101", "--destroy-guest")
        self.assertNotIn(101, self.cluster.guests)

    # update

    def test_update_passes_its_flags_on(self):
        self.labrack("update", "--vmid", "100", "--app-only", *HOST)
        self.assertEqual(self.guest.ran, ["update --app mailpit --instance default --app-only"])
        said = self.labrack("update", "--vmid", "100", "--engine-only", "--check")
        self.assertIn("checked /usr/local/bin/rack update --app mailpit --instance default --engine-only --check", said)
        self.assertEqual(len(self.guest.ran), 1)

    def test_update_asks_where_it_was_typed(self):
        for answer, ran in (("n\n", 0), ("", 0), ("y\n", 1)):
            with self.subTest(answer), patch.object(sys, "stdin", io.StringIO(answer)):
                if ran:
                    self.labrack("update", "--vmid", "100", "--prompt", *HOST)
                else:
                    self.refuses("the answer was not yes", "update", "--vmid", "100", "--prompt", *HOST)
                self.assertEqual(len(self.guest.ran), ran)

    # backup

    def test_backup(self):
        for host in ((), HOST):
            with self.subTest(host):
                final = self.dir / f"b{len(host)}"
                self.labrack("backup", "--vmid", "100", "--output", str(final), *host)
                self.assertEqual(final.read_bytes(), b"v1.2.0")
                self.assertEqual(stat.S_IMODE(final.stat().st_mode), 0o600)
                self.assertFalse([path for path in self.guest.files if "backup" in path])
                self.refuses("exists already", "backup", "--vmid", "100", "--output", str(final), *host)
        self.refuses("not a directory", "backup", "--vmid", "100", "--output", str(self.dir / "no/b"))
        self.refuses("--output", "backup", "--vmid", "100")

    # remove

    def test_remove_and_destroy_after_a_backup(self):
        for host in ((), HOST):
            with self.subTest(host):
                self.cluster.add(100)
                before = self.cluster.snapshot()[200]
                self.labrack(*DESTROY, *host)
                self.assertEqual(self.cluster.snapshot(), {200: before})
                path = self.kept().pop()
                self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)), (b"v1.2.0", 0o600))
                path.unlink()

    def test_without_a_verified_backup_nothing_is_removed(self):
        self.guest.goes_wrong["status"] = 127
        self.refuses("could not say", *DESTROY)
        self.refuses("could not say", *DESTROY, "--no-backup")
        del self.guest.goes_wrong["status"]

        def damaged(target):
            connection = SSH(self.cluster, target)
            connection.damage = lambda content: content[:-1]
            return connection
        with patch.object(self, "remote", damaged):
            self.assertRaisesRegex(Failure, "damaged on its way", self.labrack, *DESTROY, *HOST)
        self.guest.goes_wrong["backup"] = 1
        self.assertRaisesRegex(Failure, "rack backup failed", self.labrack, *DESTROY)
        with patch.object(caller.os, "link", side_effect=OSError(28, "No space left on device")):
            self.assertRaisesRegex(Failure, "No space left", self.labrack, *DESTROY)
        self.assertTrue(all(ran.startswith("backup") for ran in self.guest.ran), self.guest.ran)
        self.assertEqual((self.guest.running, self.app["status"], self.kept()), (True, "installed", []))

    def test_remove_keeps_the_guest_unless_told(self):
        self.labrack("remove", "--vmid", "100")
        self.assertEqual((self.app["status"], len(self.kept())), ("removed", 1))
        self.labrack("remove", "--vmid", "100", "--purge-data", "--no-backup")
        self.assertEqual((self.guest.apps, len(self.kept()), self.guest.running), ({}, 1, True))

    def test_another_instance_saves_the_guest(self):
        self.guest.apps["mailpit", "two"] = app(instance="two", status="removed", app_version="v1.0.0")
        for more in ((), ("--no-backup",)):
            self.refuses("also holds mailpit/two", *DESTROY, "--instance", "default", *more)
        self.refuses("name one instance .*default, mailpit/two", *DESTROY)
        self.guest.apps.popitem()
        self.guest.goes_wrong["remove"] = lambda: self.guest.apps.update({("mailpit", "new"): app(instance="new")}) or 0
        self.assertRaisesRegex(Failure, "another app instance meanwhile", self.labrack, *DESTROY)
        self.assertIn(100, self.cluster.guests)

    def test_a_terminal_is_asked_before_data_goes(self):
        terminal = io.StringIO("no\n")
        terminal.isatty = lambda: True
        with patch.object(sys, "stdin", terminal):
            self.refuses("the answer was not yes", *DESTROY)
            self.labrack(*DESTROY, "--yes")

    # Connections

    def test_a_lost_connection_says_how_to_go_on(self):
        def lost(target):
            connection = SSH(self.cluster, target)
            connection.lost = True
            return connection
        with patch.object(self, "remote", lost), self.assertRaisesRegex(places.Ended, "labrack resume") as ended:
            self.labrack("update", "--vmid", "100", *HOST)
        self.assertEqual(ended.exception.code, 255)

    def test_work_goes_on_when_nobody_can_read_the_output(self):
        class Gone(io.StringIO):
            def write(self, _):
                raise BrokenPipeError
        with patch.object(Output, "lost", False), patch.object(sys, "stdout", Gone()):
            self.assertEqual(worker.run(self.pve, 100, ["update", *worker.about(self.app)], {}), 0)
            self.assertTrue(Output.lost)
