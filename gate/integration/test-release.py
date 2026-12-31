"""One release, built by release/archive.py: what it holds, its SHA256SUMS, and the install command of the site.

The command runs as it is written. A `curl` on the PATH serves GitHub's downloads from a directory. publish.py and
generate.py run as programs against a `gh` on the PATH that records what it is asked.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "site"))
import generate  # noqa: E402

TAG = "v0.1.0-rc.1"
NAME = f"labrack-{TAG}.tar.gz"
DOWNLOADS = "https://github.com/kevinorr-dev/labrack/releases/download"
PROGRAMS = {
    "curl": '#!/bin/bash\necho "${@: -1}" >> "$LOG"\nwords=()\nfor word; do words+=("${word/#https:\\/\\/github.com/'
            'file://$SERVED}"); done\nPATH="$REAL_PATH" exec curl "${words[@]}"\n',
    "gh": "#!/bin/sh\nexit 1\n"}
GH = """#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path
body = sys.stdin.read() if sys.argv[-2:] == ["--input", "-"] else ""
with open(os.environ["LOG"], "a") as log:
    log.write(json.dumps([sys.argv[2:], body]) + "\\n")
if os.environ.get("BROKEN"):
    sys.exit("gh: Bad credentials (HTTP 401)")
if "--paginate" in sys.argv:
    print("[[]]")
elif "?name=" in sys.argv[2]:
    digest = hashlib.sha256(Path(sys.argv[-1]).read_bytes()).hexdigest()
    print(json.dumps({"state": "uploaded", "digest": "sha256:" + digest}))
else:
    print(json.dumps({"id": 7, "assets": []}))
"""


class Release(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.served = cls.dir / "kevinorr-dev/labrack/releases/download" / TAG
        subprocess.run([sys.executable, ROOT / "release/archive.py", TAG, cls.served], check=True,
                       stdout=subprocess.DEVNULL)

    def test_what_it_holds(self):
        stamp = f'\nLABRACK_RELEASE="{TAG}"\n'
        with tarfile.open(self.served / NAME) as tar:
            self.assertEqual({name.split("/")[0] for name in tar.getnames()}, {"bin", "node", "ansible"})
            script = tar.extractfile("bin/labrack").read()
        self.assertIn(stamp, script.decode())
        self.assertEqual((self.served / "labrack").read_bytes(), script)
        sums = dict(reversed(line.split("  ")) for line in (self.served / "SHA256SUMS").read_text().splitlines())
        self.assertEqual(sums, {name: hashlib.sha256((self.served / name).read_bytes()).hexdigest()
                                for name in (NAME, "labrack")})

    def test_the_install_command(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(self.dir / "kevinorr-dev", work / "kevinorr-dev")
        for name, text in PROGRAMS.items():
            (work / name).write_text(text)
            (work / name).chmod(0o755)
        env = {"PATH": f"{work}:{os.environ['PATH']}", "REAL_PATH": os.environ["PATH"], "HOME": str(work),
               "LOG": str(work / "log"), "SERVED": str(work)}
        command = generate.command("kevinorr-dev/labrack", TAG, "mailpit") + " --help"

        def run(*downloads):
            (work / "log").write_text("")
            done = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL)
            self.assertEqual((work / "log").read_text().splitlines(),
                             [f"{DOWNLOADS}/{TAG}/{name}" for name in downloads])
            return done

        done = run("labrack", NAME, "SHA256SUMS")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("usage", done.stdout)
        with open(work / "kevinorr-dev/labrack/releases/download" / TAG / NAME, "ab") as archive:
            archive.write(b"x")
        done = run("labrack", NAME, "SHA256SUMS")
        self.assertEqual(done.returncode, 1)
        self.assertIn("nothing was changed", done.stderr)
        (work / "kevinorr-dev/labrack/releases/download" / TAG / "labrack").unlink()
        self.assertNotEqual(run("labrack").returncode, 0)

    def test_publish_and_site_as_programs(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (work / "gh").write_text(GH)
        (work / "gh").chmod(0o755)
        env = {**os.environ, "PATH": f"{work}:{os.environ['PATH']}", "LOG": str(work / "log")}

        def run(*command, **more):
            (work / "log").write_text("")
            done = subprocess.run([sys.executable, "-B", *command], env=env | more, capture_output=True, text=True)
            return done, [json.loads(line) for line in (work / "log").read_text().splitlines()]

        done, calls = run(ROOT / "release/publish.py", "rc")
        self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "published v0.1.0-rc.1"), done.stderr)
        uploads = [words[0].partition("?name=")[2] for words, _ in calls if "?name=" in words[0]]
        self.assertEqual(uploads, [NAME, "labrack", "SHA256SUMS"])
        self.assertEqual(json.loads(calls[-1][1]), {"draft": False, "make_latest": "false"})
        done, calls = run(ROOT / "release/publish.py", "production", "--version", "v0.1.0", "--ref", "0" * 40,
                          "--tree", ROOT, GITHUB_REF="refs/heads/main")
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(calls)
        done, _ = run(ROOT / "site/generate.py", work / "site")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads((work / "site/channels/stable.json").read_text())["tag"], None)
        for command in ([ROOT / "release/publish.py", "rc"], [ROOT / "site/generate.py", work / "none"]):
            done, calls = run(*command, BROKEN="1")
            self.assertEqual((done.returncode, len(calls)), (1, 1), done.stdout)
            self.assertIn("HTTP 401", done.stderr)
        self.assertFalse((work / "none").exists())

    def test_the_apps_of_a_release(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = work / "source"
        manifest = source / "ansible/roles/a/b/apps/mailpit.yml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text("")
        manifest.with_name("example.txt").write_text("")
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit",
                                                   "-qm", "x"]):
            subprocess.run(["git", "-C", source, *words], check=True)
        checkout = work / "checkout"
        subprocess.run(["git", "clone", "-q", "--no-tags", "--depth=1", source.as_uri(), checkout], check=True)
        subprocess.run(["git", "-C", source, "tag", TAG], check=True)
        self.assertEqual(generate.released(checkout, TAG), {"mailpit"})
        self.assertRaises(subprocess.CalledProcessError, generate.released, checkout, "v9.9.9")
