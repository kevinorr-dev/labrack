"""node/settings.py: which source of a setting counts, and which values are refused."""
import unittest

from node import Failure, settings


class Settings(unittest.TestCase):
    def resolve(self, flags=None, environ=None, file=""):
        return settings.with_defaults(settings.resolve(flags or {}, environ or {}, file, "labrack.env"))

    def test_a_flag_comes_before_the_environment_and_that_before_the_file(self):
        file = "# a comment\n\nLABRACK_STORAGE=file\nexport LABRACK_BRIDGE='vmbr1'\nLABRACK_VLAN = 3\n"
        self.assertRaisesRegex(Failure, "line 5", self.resolve, file=file)
        file = file.replace(" = ", "=")
        for flags, environ, expected in (({}, {}, "file"), ({}, {"LABRACK_STORAGE": "env"}, "env"),
                                         ({}, {"LABRACK_STORAGE": ""}, "file"),
                                         ({"storage": "flag"}, {"LABRACK_STORAGE": "env"}, "flag")):
            with self.subTest(expected, environ=environ):
                found = self.resolve(flags, environ, file)
                self.assertEqual((found["storage"], found["bridge"], found["vlan"]), (expected, "vmbr1", 3))

    def test_without_any_file_the_defaults_are_enough(self):
        found = self.resolve(environ={"LABRACK_LAB_DIR": "/not/a/setting"})
        self.assertEqual({name: value for name, value in found.items() if value is not None},
                         {"target": "docker-lxc", "bridge": "vmbr0", "ip": "dhcp"})

    def test_refuses(self):
        for name, value in (("storage", ""), ("vmid", "99"), ("vmid", "1e3"), ("vmid", "\u0661\u0661\u0661"),
                            ("vlan", "4095"), ("instance", "Two"), ("instance", "a--b"), ("name", "-a"),
                            ("name", "a,ip=x"), ("bridge", "vmbr0,tag=1"), ("storage", "a:b"), ("target", "vm"),
                            ("pve_host", "-oProxyCommand=x"), ("ip", "192.0.2.10"), ("ip", "192.0.2.10/24"),
                            ("ip", "192.0.2.10/24,gw=198.51.100.1"), ("ip", "192.0.2.10/24,gw=192.0.2.1,dns=x"),
                            ("ip", "dhcp,tag=1")):
            with self.subTest(name, value=value), self.assertRaisesRegex(Failure, f"^--{name.replace('_', '-')}"):
                self.resolve({name: value})
        self.assertRaisesRegex(Failure, "line 1", self.resolve, file="LABRACK_STROAGE=x")
        self.assertRaisesRegex(Failure, "line 1", self.resolve, file="LABRACK_CHANNEL=stable")
        self.assertRaisesRegex(Failure, "LABRACK_VMID in labrack.env", self.resolve, file="LABRACK_VMID=x")
