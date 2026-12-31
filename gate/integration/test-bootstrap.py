"""bin/labrack as a program: from each kind of archive to node/ on another machine, whose SSH is a shell on this one."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from node import archive, ssh

ROOT = Path(__file__).resolve().parents[2]
TAG = "v0.1.0-rc.1"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
NAME = f"labrack-{TAG}.tar.gz"
PROGRAMS = {
    # Every directory that is made for labrack, to see that none is left
    "bin/mktemp": '#!/bin/sh\nd=$(/usr/bin/env PATH="$REAL_PATH" mktemp "$@") && echo "$d" >> "$LOG" && echo "$d"\n',
    "bin/ssh": '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\necho "ssh $2" >> "$LOG"\n'
               'PATH="$NODE:$PATH" exec sh -c "$3"\n',
    "node/pvesh": '#!/bin/sh\necho "pvesh $2" >> "$LOG"; echo "[]"\n'}


class Bootstrap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.made = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        for _ in range(2):  # the second build replaces the first with the same bytes
            subprocess.run([sys.executable, ROOT / "release/archive.py", TAG, cls.made / "release"], check=True,
                           stdout=subprocess.DEVNULL)
            sums = (cls.made / "release/SHA256SUMS").read_text()
            cls.sums = getattr(cls, "sums", sums)
            assert sums == cls.sums, "two builds of the same files differ"

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(self.made / "release", self.dir / "release")
        self.archive, self.log = self.dir / "release" / NAME, self.dir / "log"
        self.log.touch()
        for name, text in PROGRAMS.items():
            path = self.dir / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        self.env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "REAL_PATH": os.environ["PATH"],
                    "HOME": str(self.dir), "LOG": str(self.log), "NODE": str(self.dir / "node")}

    def tearDown(self):
        for line in self.log.read_text().splitlines():
            if line.startswith("/"):
                self.assertFalse(Path(line).exists(), f"{line} was left behind")

    def labrack(self, *words, script=ROOT / "bin/labrack", **environ):
        return subprocess.run(["bash", "-c", Path(script).read_text(), "labrack", "resume", "--vmid", "100",
                               "--pve-host", "node", *map(str, words)], env=self.env | environ, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)

    def reaches_the_node(self, *words, **more):
        self.log.write_text("")
        done = self.labrack(*words, **more)
        self.assertEqual((done.returncode, done.stderr), (1, "labrack: there is no guest 100\n"))
        self.assertIn("pvesh /cluster/resources", self.log.read_text())

    def refuses(self, text, *words, made=0, **more):
        """It ends before it reaches the node, having made this many directories."""
        self.log.write_text("")
        done = self.labrack(*words, **more)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(text, done.stderr)
        self.assertEqual(len(self.log.read_text().splitlines()), made, self.log.read_text())

    def test_an_archive(self):
        digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.reaches_the_node("--archive", self.archive)
        self.reaches_the_node(LABRACK_ARCHIVE=str(self.archive))
        settings = self.dir / ".config/labrack/labrack.env"
        settings.parent.mkdir(parents=True)
        settings.write_text(f"LABRACK_CHANNEL=rc\nexport LABRACK_ARCHIVE='{self.archive}'\n")
        self.refuses("give one of")
        settings.write_text(f"export LABRACK_ARCHIVE='{self.archive}'\n")
        self.reaches_the_node()
        settings.unlink()
        (self.archive.parent / "SHA256SUMS").unlink()
        self.reaches_the_node(f"--archive={self.archive}", f"--sha256={digest}")
        self.refuses("no SHA256SUMS beside it", "--archive", self.archive)
        self.refuses("expected 0000", "--archive", self.archive, "--sha256", "0" * 64, made=1)
        self.refuses("not a SHA-256", "--archive", self.archive, "--sha256", "x")
        self.refuses("--archive needs a value", "--archive", "")

    def test_a_damaged_archive(self):
        whole = self.archive.read_bytes()
        self.archive.write_bytes(whole[:-1] + bytes([whole[-1] ^ 1]))
        self.refuses("nothing was changed", "--archive", self.archive, made=1)

    def test_a_release(self):
        """The script that a release brings downloads that release."""
        site = {"LABRACK_GITHUB": f"file://{self.dir}", "LABRACK_SITE": f"file://{self.dir}"}
        downloads = self.dir / "kevinorr-dev/labrack/releases/download"
        downloads.mkdir(parents=True)
        self.archive.parent.rename(downloads / TAG)
        self.reaches_the_node(script=downloads / TAG / "labrack", **site)
        (self.dir / "channels").mkdir()
        for name, tag in (("rc", TAG), ("stable", None)):
            (self.dir / f"channels/{name}.json").write_text(json.dumps({"tag": tag}))
        self.reaches_the_node("--channel", "rc", **site)
        self.refuses("stable has no release yet", made=1, **site)
        (downloads / TAG / "SHA256SUMS").write_text(f"{'0' * 64}  {NAME}\n")
        self.refuses("nothing was changed", "--channel", "rc", made=1, **site)

    def test_a_commit(self):
        """GitHub's archive of a commit has a directory around everything, and no stamp."""
        site = {"LABRACK_GITHUB": f"file://{self.dir}"}
        target = self.dir / f"kevinorr-dev/labrack/archive/{COMMIT}.tar.gz"
        target.parent.mkdir(parents=True)
        for part in ("bin", "node", "ansible/roles"):
            shutil.copytree(ROOT / part, self.dir / f"labrack-{COMMIT}" / part)
        subprocess.run(["tar", "-czf", target, "-C", self.dir, f"labrack-{COMMIT}"], check=True)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        self.reaches_the_node("--ref", COMMIT, "--sha256", digest, **site)
        self.refuses("--sha256", "--ref", COMMIT, **site)
        self.refuses("a whole commit ID", "--ref", COMMIT[:12], "--sha256", digest, **site)
        found = archive.Archive(target, self.dir / f"labrack-{COMMIT}")
        self.assertEqual((found.release, found.strip), (f"v0.0.0-archive-{digest[:12]}", 1))
        with patch.dict(os.environ, self.env):  # the node has the same archive, unpacked without that directory
            there = ssh.SSH("node")
            directory = Path(there.open(target, digest, found.strip))
            again = archive.Archive(directory / "archive", directory / "tree")
            self.assertEqual((again.release, again.strip), (found.release, found.strip))
            self.assertTrue(there.close(str(directory)))

    def test_files_there_and_back(self):
        digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        with patch.dict(os.environ, self.env):
            there = ssh.SSH("node")
            self.assertRaises(ssh.Failure, there.open, self.archive, "0" * 64, 0)
            directory = there.open(self.archive, digest, 0)
            self.assertEqual(Path(directory).stat().st_mode & 0o777, 0o700)
            (self.dir / "bundle").write_bytes(os.urandom(100_000))
            there.put(directory, "bundle", self.dir / "bundle")
            with open(self.dir / "back", "wb") as out:
                self.assertTrue(there.fetch(directory, "bundle", out))
                self.assertFalse(there.fetch(directory, "missing", out))
            self.assertEqual((self.dir / "back").read_bytes(), (self.dir / "bundle").read_bytes())
            # What still runs there when the caller goes is ended first
            job = subprocess.Popen(["sleep", "60"])
            Path(directory, "pid").write_text(str(job.pid))
            closed = subprocess.Popen(there.command(["sh", "-c", ssh.CLOSE, "labrack", directory]))
            self.assertEqual(job.wait(10), -15)
            self.assertEqual(closed.wait(10), 0)
