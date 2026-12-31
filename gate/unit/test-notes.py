"""node/notes.py: a guest that lies, and an operator who writes in the same Notes."""
import json
import unittest

from fake.proxmox import Cluster, Proxmox, app
from node import Failure, notes

OWN = "Mine: <b>50%</b> \u00fc\n\n- a list"


class Notes(unittest.TestCase):
    def setUp(self):
        self.cluster = Cluster()
        self.guest = self.cluster.add(100)
        self.pve = Proxmox(self.cluster)

    def refresh(self, **more):
        notes.refresh(self.pve, 100, [app(app_version="v1.2.0", **more)])
        return self.guest.config["description"]

    def test_status_that_is_refused(self):
        good = json.dumps(app())
        self.assertEqual(notes.parse(good.encode())[0]["app"], "mailpit")
        self.assertEqual(notes.parse(b""), [])
        for name, payload in {
                "large": good + " " * notes.LIMIT, "twice": good.replace("{", '{"app": "other", ', 1),
                "twice inside": good.replace('"port": 8025', '"port": 1, "port": 8025'), "not JSON": good[:-1],
                "deep": "[" * 60000, "no object": "[]", "name": good.replace('"mailpit"', '"../x"'),
                "port": good.replace("8025", '"80@evil.example"'), "port number": good.replace("8025", "80250"),
                "bool port": good.replace("8025", "true"), "scheme": good.replace('"smtp"}', "1}"),
                "version": good.replace('"app_version": null', '"app_version": ["x"]')}.items():
            with self.subTest(name):
                self.assertRaisesRegex(Failure, "the guest's status is", notes.parse, payload.encode())
        self.assertRaises(Failure, notes.parse, b"\xff")

    def test_hostile_text_is_shown_as_text(self):
        for text, shown in (("v1.30.0-rc.1", "v1.30.0-rc.1"), ("[a](http://x)", r"\[a\]\(http\:\/\/x\)"),
                            ("<img src=x>", r"&lt;img src\=x&gt;"), ("&lt;", r"&amp;lt\;"),
                            ("a\n# b\r\u2028c", r"a \# b c"),
                            ("\\[x]", r"\\\[x\]"), ("https://x", r"https\:\/\/x"), ("`x`*_~|", r"\`x\`\*\_\~\|")):
            with self.subTest(text):
                self.assertEqual(notes.escape(text), shown)
        for marker in (notes.START, notes.END):
            self.assertNotIn(marker, notes.escape(marker))
            self.assertEqual(self.refresh(status=marker).count(marker), 1)

    def test_links(self):
        self.assertIn("<http://192.0.2.10:8025>", self.refresh())
        self.assertIn("192.0.2.10:80 (javascript)", self.refresh(ports={"x": {"port": 80, "scheme": "javascript"}}))
        for url in ("javascript:alert(1)", "ftp://192.0.2.1", "http://user@192.0.2.1", "http://a:b@192.0.2.1/",
                    "http:///x", "http://192.0.2.1/> <b>", "http://192.0.2.1/)[x"):
            with self.subTest(url):
                self.assertRaises(Failure, notes.link, url)

    def test_the_operators_text_stays(self):
        self.guest.config["description"] = OWN + "\n"
        first = self.refresh()
        self.assertTrue(first.startswith(OWN + "\n\n" + notes.START), first)
        self.guest.config["description"] = first + "below\n"
        second = self.refresh(status="stopped")
        self.assertTrue(second.startswith(OWN) and second.endswith(f"{notes.END}\nbelow\n"), second)
        self.assertIn("stopped", second)
        self.cluster.calls.clear()
        self.refresh(status="stopped")
        self.assertFalse([call for call in self.cluster.calls if call.startswith("set")])  # nothing changed

    def test_what_is_never_written(self):
        for name, text in {"no end": f"{OWN}{notes.START}", "two": f"{notes.START}{notes.END}" * 2,
                           "wrong order": f"{notes.END}{OWN}{notes.START}", "full": "x" * 8100}.items():
            with self.subTest(name):
                self.guest.config["description"] = text
                self.assertRaises(Failure, self.refresh)
                self.assertEqual(self.guest.config["description"], text)

    def test_a_change_by_someone_else_is_not_overwritten(self):
        def edit(**changes):
            self.cluster.before["set"] = lambda: self.guest.config.update(changes)
        edit(description="typed just now\n")
        self.assertTrue(self.refresh().startswith("typed just now\n\n" + notes.START))
        edit(tags="_+lab", description="theirs")
        self.assertRaisesRegex(Failure, "not Labrack's", self.refresh, status="stopped")
        self.assertEqual(self.guest.config["description"], "theirs")
