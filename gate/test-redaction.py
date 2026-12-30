#!/usr/bin/env python3
""".sinew/redact and .githooks/pre-push, with made-up private values."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = "# made up\n198\\.51\\.100\\.\\d+\t<lab-ip>\nsecret-node\t<pve-node>\n"


def run(command, cwd=ROOT, text=b"", **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LABRACK_"))}
    base.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", **env)
    return subprocess.run([str(c) for c in command], cwd=cwd, input=text, capture_output=True, env=base)


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.rules = self.dir / "rules"
        self.rules.write_text(RULES)


class Redact(Case):
    def redact(self, text, file=None):
        return run([ROOT / ".sinew/redact"], text=text, LABRACK_REDACT_FILE=str(file or self.rules))

    def test_replaces_only_private_values(self):
        done = self.redact(b"#### Done\r\nSECRET-node at 198.51.100.7\n\xff\\1 192.0.2.1")
        self.assertEqual(done.stdout, b"#### Done\r\n<pve-node> at <lab-ip>\n\xff\\1 192.0.2.1")

    def test_fails_closed(self):
        self.assertNotEqual(run([ROOT / ".sinew/redact"], text=b"x").returncode, 0)
        self.assertNotEqual(self.redact(b"x", self.dir / "missing").returncode, 0)
        for bad in ("", "# only a comment\n", "no tab\n", "(\t<x>\n", "a*\t<x>\n", "a\t \n"):
            self.rules.write_text(bad)
            done = self.redact(b"x")
            self.assertEqual((done.returncode, done.stdout), (1, b""), bad)


class PrePush(Case):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "repo"
        self.git("init", "-q", "--bare", self.dir / "origin", cwd=self.dir)
        self.git("init", "-q", "-b", "main", self.repo, cwd=self.dir)
        for name in (".sinew/redact", ".githooks/pre-push"):
            path = self.repo / name
            path.parent.mkdir()
            path.write_bytes((ROOT / name).read_bytes())
            path.chmod(0o755)
        for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("core.hooksPath", ".githooks"),
                           ("labrack.redactFile", self.rules)):
            self.git("config", key, value)
        self.git("remote", "add", "origin", self.dir / "origin")
        self.commit("start", "a", "clean\n")
        self.assertEqual(self.push().returncode, 0)

    def git(self, *args, cwd=None):
        done = run(["git", *args], cwd=cwd or self.repo)
        self.assertEqual(done.returncode, 0, done.stderr)

    def commit(self, message, name, text):
        (self.repo / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def push(self, *refs):
        return run(["git", "push", "origin", *(refs or ["main"])], cwd=self.repo)

    def refused(self, *refs):
        done = self.push(*refs)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(b"pre-push: refused", done.stderr)
        self.assertNotIn(b"secret-node", done.stderr.split(b"error:")[0])

    def test_clean_push_passes(self):
        self.commit("more", "a", "still clean\n")
        self.assertEqual(self.push().returncode, 0)

    def test_added_line(self):
        self.commit("more", "a", "secret-node\n")
        self.refused()

    def test_line_that_looks_like_a_diff_header(self):
        self.commit("more", "a", "++ b/secret-node\n")
        self.refused()

    def test_value_removed_by_a_later_commit(self):
        self.commit("more", "a", "secret-node\n")
        self.commit("undo", "a", "clean\n")
        self.refused()

    def test_message(self):
        self.commit("on secret-node", "a", "x\n")
        self.refused()

    def test_file_name(self):
        self.commit("more", "secret-node.yml", "x\n")
        self.refused()

    def test_branch_name(self):
        self.refused("main:refs/heads/secret-node")

    def test_missing_patterns(self):
        self.rules.unlink()
        self.commit("more", "a", "x\n")
        self.refused()


if __name__ == "__main__":
    unittest.main()
