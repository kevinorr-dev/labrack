"""Which guests labrack touches, and what it makes a new one of."""
import shutil

from fake.proxmox import NEWEST, Proxmox
from node import Failure, guests, notes, up
from unit.cluster import Case

HOST = ("--pve-host", "one")


class Ownership(Case):
    def test_every_command_leaves_a_guest_alone_that_is_not_labracks(self):
        commands = (["resume"], ["update"], ["update", "--check"], ["backup", "--output", str(self.dir / "b")],
                    ["remove"], ["remove", "--destroy-guest", "--no-backup"])
        for tags in ("", "_+lab", "_+lab;_-debian;_mailpit", "_+labrack;_+lab", "_+labrack2", "x_+labrack", "labrack"):
            self.cluster.add(100, tags=tags)
            for command in commands:
                with self.subTest(tags, command=command):
                    self.refuses("not Labrack's", *command, "--vmid", "100")
        self.cluster.add(100, kind="qemu")
        self.refuses("virtual machine", "remove", "--vmid", "100", "--destroy-guest", "--no-backup")
        self.assertFalse([call for call in self.cluster.calls if not call.startswith("get")])
        self.refuses("no guest 101", "resume", "--vmid", "101")
        self.refuses("--vmid", "resume")

    def test_a_tag_that_goes_during_a_removal_saves_the_guest(self):
        guest = self.cluster.add(100)
        guest.goes_wrong["remove"] = lambda: guest.config.update(tags="_+lab") or 0
        self.assertRaisesRegex(Failure, "not Labrack's", self.labrack, "remove", "--vmid", "100", "--destroy-guest")
        self.assertIn(100, self.cluster.guests)

    def test_a_guest_on_another_node_is_reached_there(self):
        for host in ((), HOST):
            with self.subTest(host):
                guest = self.cluster.add(100, node="two", version="v1.0.0")
                bundle = self.dir / f"bundle{len(host)}"
                self.labrack("backup", "--vmid", "100", "--output", str(bundle), *host)
                self.assertEqual(bundle.read_bytes(), b"v1.0.0")
                self.assertEqual(len(guest.ran), 1)
                self.refuses("is on two, not on one", "resume", "--vmid", "100", "--node", "one", *host)


class Up(Case):
    def test_a_new_guest(self):
        for host in ((), HOST):
            with self.subTest(host):
                self.cluster.guests.clear()
                other = self.cluster.add(100, tags="").config
                before = dict(other)
                said = self.labrack("up", "mailpit", "--instance", "two", "--vlan", "9", *host)
                guest = self.cluster.guests[101]
                self.assertEqual(other, before)
                self.assertEqual(guest.config["tags"], "_+labrack;_-debian;_-docker;_-lxc;_mailpit--two")
                self.assertEqual(guest.config["net0"], "name=eth0,bridge=vmbr0,ip=dhcp,tag=9")
                self.assertEqual((guest.config["hostname"], guest.config["rootfs"]), ("mailpit-two", "tank:8"))
                self.assertEqual(guest.ran, ["install --app mailpit --instance two"])
                self.assertIn(notes.START, guest.config["description"])
                self.assertIn("guest 101 is ready at 192.0.2.10", said)

    def test_an_archive_with_a_directory_around_it(self):
        """As GitHub's of a commit, which is unpacked again on each node and in the guest."""
        shutil.rmtree(self.work)
        self.unpacked("labrack-0123")
        for host in ((), HOST):
            for node in ("one", "two"):
                with self.subTest(host, node=node):
                    self.cluster.guests.clear()
                    self.labrack("up", "mailpit", "--node", node, *host)
                    self.assertEqual(self.cluster.guests[100].ran, ["install --app mailpit --instance default"])

    def test_two_guests_with_one_name(self):
        self.labrack("up", "mailpit", "--name", "same")
        self.labrack("up", "mailpit", "--name", "same")
        self.assertEqual([guest.config["hostname"] for guest in self.cluster.guests.values()], ["same", "same"])

    def test_refusals_create_nothing(self):
        self.cluster.add(100)
        self.refuses("VMID 100 is taken by mailpit on one", "up", "mailpit", "--vmid", "100")
        self.refuses("no app nothing; this release has mailpit", "up", "nothing")
        self.refuses("name an app: mailpit", "up")
        self.refuses("no such bundle", "up", "mailpit", "--restore", str(self.dir / "none"))
        self.refuses("can't be used; .*: tank", "up", "mailpit", "--storage", "local")
        self.refuses("there is no node three", "up", "mailpit", "--node", "three")
        self.cluster.storages["pool"] = "rootdir"
        self.refuses("--storage; .*: pool, tank", "up", "mailpit")
        self.cluster.storages = {"local": "vztmpl"}
        self.refuses("--storage; .*: none", "up", "mailpit")
        self.assertFalse([call for call in self.cluster.calls if not call.startswith("get")])

    def test_a_vmid_that_is_taken_meanwhile(self):
        def take():
            self.cluster.add(100, tags="theirs", version=None)
        self.cluster.before["create"] = take
        self.labrack("up", "mailpit")
        self.assertEqual(self.cluster.guests[100].config["tags"], "theirs")
        self.assertIn(101, self.cluster.guests)
        self.cluster.guests.clear()
        self.cluster.before["create"] = take
        self.assertRaisesRegex(Failure, "could not be created: CT 100 already exists", self.labrack, "up", "mailpit",
                               "--vmid", "100")
        self.assertEqual({vmid: guest.config["tags"] for vmid, guest in self.cluster.guests.items()}, {100: "theirs"})

    def test_the_newest_cached_template_else_a_download(self):
        cached = self.cluster.templates
        for name in ("debian-13-standard_13.10-1_amd64.tar.zst", "debian-13-standard_13.9-1_amd64.tar.zst",
                     "debian-12-standard_12.9-1_amd64.tar.zst", "debian-13-turnkey-x_19-1_amd64.tar.zst"):
            cached.append(f"local:vztmpl/{name}")
        with_download = "local:vztmpl/debian-13-standard_13.2-1_amd64.tar.zst"
        for templates, expected, downloads in ((cached, cached[1], 0), ([], with_download, 1)):
            with self.subTest(expected):
                self.cluster.templates, self.cluster.calls = templates, []
                chosen = guests.choose_template(Proxmox(self.cluster))
                self.assertEqual(chosen, expected)
                self.assertEqual(sum(call.startswith("download") for call in self.cluster.calls), downloads)

    def test_a_failure_before_rack_starts_removes_the_guest(self):
        def fail():
            raise Failure("broken")
        for method in ("start", "push", "exec"):
            with self.subTest(method):
                self.cluster.before[method] = fail
                self.refuses("broken", "up", "mailpit")
        self.cluster.before["start"] = lambda: setattr(self.cluster.guests[100], "address", "169.254.1.1/16")
        self.refuses("got no IPv4 address", "up", "mailpit")

    def test_a_failed_installation_is_kept_and_resume_ends_it(self):
        bundle = self.dir / "bundle"
        bundle.write_bytes(b"v1.0.0")
        for more, first, version in (((), "install", NEWEST), (("--restore", str(bundle)), "restore", "v1.0.0")):
            for wrong in (1, None):
                with self.subTest(first, wrong=wrong):
                    self.cluster.guests.clear()

                    def break_it(command=first, code=wrong):
                        self.cluster.guests[100].goes_wrong[command] = code
                    self.cluster.before["start"] = break_it
                    self.assertRaisesRegex(Failure, "labrack resume --vmid 100", self.labrack, "up", "mailpit", *more)
                    self.labrack("resume", "--vmid", "100")
                    guest = self.cluster.guests[100]
                    self.assertEqual(guest.apps["mailpit", "default"]["app_version"], version)
                    self.assertNotIn(up.RESTORE, guest.files)
