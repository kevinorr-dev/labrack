"""gate/affected.py on real commits: ranges, odd names, and arguments that name no change."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "affected.py"
MAIL, WEB = "ansible/roles/email-testing/mailpit", "ansible/roles/web/sites"
FILES = [f"{MAIL}/apps/mailpit.yml", f"{WEB}/apps/blog.yml", f"{WEB}/apps/wiki.yml", "bin/rack"]


class Affected(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.env = {"PATH": os.environ["PATH"], "HOME": temp.name, "GIT_CONFIG_NOSYSTEM": "1"}
        self.git("init", "-q")
        for name in FILES:
            self.write(name, name)
        self.commit()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.dir,
                       env=self.env, check=True, capture_output=True)

    def write(self, name, text):
        (self.dir / name).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(text)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "change")

    def run_it(self, *args, cwd="."):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.dir / cwd, env=self.env,
                              capture_output=True, text=True)

    def affects(self, apps, *args, **options):
        done = self.run_it(*args or ["HEAD~1", "HEAD"], **options)
        self.assertEqual((done.returncode, done.stdout.split()), (0, apps), done.stderr)

    def test_changes_add_up_over_commits(self):
        self.write(f"{MAIL}/apps/mailpit.yml", "changed")
        self.commit()
        self.write(f"{WEB}/apps/wiki.yml", "changed")
        self.commit()
        self.affects(["wiki"], "HEAD~1")
        self.affects(["wiki"], "HEAD~1..HEAD")
        self.affects(["wiki"], "HEAD~1..")
        self.affects(["mailpit"], "HEAD~2..HEAD~1")
        self.affects(["mailpit", "wiki"], "HEAD~2")
        self.affects(["mailpit", "wiki"], "HEAD~2..HEAD")
        self.affects(["mailpit", "wiki"], "HEAD~2...HEAD")
        self.affects([], "HEAD", "HEAD")
        self.affects(["mailpit", "wiki"], "HEAD~2", cwd="ansible/roles")

    def test_new_moved_and_odd_files(self):
        self.write(f"{WEB}/apps/shop.yml", "new")
        self.write(f"{WEB}/apps/notes.txt", "not a manifest, so every app of the role")
        self.commit()
        self.affects(["blog", "shop", "wiki"])
        self.git("mv", f"{WEB}/apps/shop.yml", f"{MAIL}/apps/store.yml")
        self.commit()
        self.affects(["store"])
        self.write(f'{WEB}/files/a "quoted" é\nname', "x")
        self.commit()
        self.affects(["blog", "wiki"])
        (self.dir / f"{WEB}/apps/wiki.yml").unlink()
        self.commit()
        self.affects([])

    def test_no_answer_is_a_failure(self):
        for args in ([], ["no-such-commit"], ["HEAD", "no-such-commit"], ["", "HEAD"], ["--stat"], ["a", "b", "c"],
                     ["..HEAD"], ["...HEAD"], ["HEAD~1..HEAD", "HEAD"], ["no-such..HEAD"]):
            done = self.run_it(*args)
            self.assertNotEqual((done.returncode, args), (0, args), done.stdout)
            self.assertEqual(done.stdout, "")
