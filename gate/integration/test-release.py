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
    if "releases" in sys.argv[2]:
        print(json.dumps([json.loads(os.environ.get("RELEASES", "[]"))]))
    else:
        print(json.dumps([json.loads(os.environ.get("TAGS", "[]"))]))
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
        head = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()

        def run(*command, **more):
            (work / "log").write_text("")
            done = subprocess.run([sys.executable, "-B", *command], env=env | more, capture_output=True, text=True)
            return done, [json.loads(line) for line in (work / "log").read_text().splitlines()]

        done, calls = run(ROOT / "release/publish.py", "rc")
        self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "published v0.1.0-rc.1"), done.stderr)
        uploads = [words[0].partition("?name=")[2] for words, _ in calls if "?name=" in words[0]]
        self.assertEqual(uploads, [NAME, "labrack", "SHA256SUMS"])
        self.assertEqual(json.loads(calls[-1][1]), {"draft": False, "make_latest": "false"})
        # Re-running rc for a commit that already has a published RC publishes nothing
        existing_rc = json.dumps([{"tag_name": TAG, "target_commitish": head, "draft": False, "prerelease": True}])
        done, calls = run(ROOT / "release/publish.py", "rc", RELEASES=existing_rc)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "already published"), done.stderr)
        self.assertEqual(len(calls), 1)
        # Planning a production release resolves defaults from the published RC
        done, _ = run(ROOT / "release/publish.py", "plan", RELEASES=existing_rc, GITHUB_REF="refs/heads/main")
        self.assertEqual((done.returncode, done.stdout.splitlines()),
                         (0, ["candidate=v0.1.0-rc.1", "version=v0.1.0"]), done.stderr)
        # Publishing a production release checks the candidate tag and uploads assets stamped with the production version
        tested = work / "tested"
        subprocess.run(["git", "clone", "-q", "--no-tags", "--depth=1", ROOT.as_uri(), tested], check=True)
        subprocess.run(["git", "-C", tested, "tag", TAG], check=True)
        done, calls = run(ROOT / "release/publish.py", "production", "--candidate", TAG, "--version", "v0.1.0",
                          "--tree", tested, RELEASES=existing_rc, GITHUB_REF="refs/heads/main")
        self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "published v0.1.0"), done.stderr)
        uploads = [words[0].partition("?name=")[2] for words, _ in calls if "?name=" in words[0]]
        self.assertEqual(uploads, ["labrack-v0.1.0.tar.gz", "labrack", "SHA256SUMS"])
        self.assertEqual(json.loads(calls[-1][1]), {"draft": False, "make_latest": "true"})
        # Refuses when no published RC exists
        done, calls = run(ROOT / "release/publish.py", "plan", GITHUB_REF="refs/heads/main")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no published release candidate", done.stderr)
        # Site with no production release produces catalog.json and index.html, no channels/
        done, _ = run(ROOT / "site/generate.py", work / "site", RELEASES=existing_rc)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads((work / "site/catalog.json").read_text()), {"release": None, "apps": []})
        self.assertFalse((work / "site/channels").exists())
        for command in ([ROOT / "release/publish.py", "rc"], [ROOT / "site/generate.py", work / "none"]):
            done, calls = run(*command, BROKEN="1")
            self.assertEqual((done.returncode, len(calls)), (1, 1), done.stdout)
            self.assertIn("HTTP 401", done.stderr)
        self.assertFalse((work / "none").exists())

    def test_the_apps_of_a_release(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = work / "source"
        shutil.copytree(ROOT / "ansible/roles/email-testing/mailpit", source / "ansible/roles/email-testing/mailpit")
        manifest = source / "ansible/roles/email-testing/mailpit/apps/mailpit.yml"
        original = manifest.read_text()
        # A key that this checkout's rules don't know, as a release from before a change of them has
        manifest.write_text(original.replace("summary: ", "summary: Released ") + "retired_key: 1\n")
        for words in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit",
                                                   "-qm", "released"]):
            subprocess.run(["git", "-C", source, *words], check=True)
        subprocess.run(["git", "-C", source, "tag", "v0.1.0"], check=True)
        # Change the manifest on main after the tag: apps_of must still read the tag's manifest
        manifest.write_text(original.replace("summary: ", "summary: Main "))
        for words in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "main"]):
            subprocess.run(["git", "-C", source, *words], check=True)
        checkout = work / "checkout"
        subprocess.run(["git", "clone", "-q", "--no-tags", "--depth=1", source.as_uri(), checkout], check=True)
        found = generate.apps_of(checkout, "v0.1.0")
        self.assertEqual([app["id"] for app in found], ["mailpit"])
        self.assertTrue(found[0]["summary"].startswith("Released "))
        self.assertRaises(subprocess.CalledProcessError, generate.apps_of, checkout, "v9.9.9")
        # A full clone that lacks the tag fetches it and stays full
        full = work / "full"
        subprocess.run(["git", "clone", "-q", "--no-tags", source.as_uri(), full], check=True)
        generate.apps_of(full, "v0.1.0")
        shallow = subprocess.run(["git", "-C", full, "rev-parse", "--is-shallow-repository"], capture_output=True,
                                 text=True, check=True)
        self.assertEqual(shallow.stdout.strip(), "false")
