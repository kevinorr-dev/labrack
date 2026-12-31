"""gate/affected.py: which apps a changed path to a manifest, a role, the engine or anything else names."""
import unittest

from affected import affected

MAIL, WEB = "ansible/roles/email-testing/mailpit", "ansible/roles/web/sites"
FILES = [f"{MAIL}/apps/mailpit.yml", f"{MAIL}/tasks/main.yml", f"{WEB}/apps/blog.yml", f"{WEB}/apps/wiki.yml",
         f"{WEB}/templates/docker-compose.yml.j2", "README.md"]
ALL = ["blog", "mailpit", "wiki"]


class Affected(unittest.TestCase):
    def test_changed_paths(self):
        for changed, apps in (
                ([f"{MAIL}/apps/mailpit.yml"], ["mailpit"]), ([f"{WEB}/apps/blog.yml"], ["blog"]),
                ([f"{WEB}/templates/docker-compose.yml.j2"], ["blog", "wiki"]),
                ([f"{MAIL}/tasks/main.yml"], ["mailpit"]),
                (["bin/rack"], ALL), (["node/create"], ALL), (["ansible/ansible.cfg"], ALL),
                (["ansible/plugins/callback/labrack.py"], ALL), (["ansible/collections/manifest.json"], ALL),
                (["ansible/playbooks/update.yml"], ALL), (["ansible/tasks/backup.yml"], ALL),
                (["ansible/requirements.txt"], ALL), (["README.md"], []), (["gate/test.sh"], []), ([], []),
                (["binary", "docs/ansible/roles/web/sites/apps/blog.yml"], []),
                ([f"{WEB}/apps/gone.yml"], []),  # a deleted manifest names no app
                ([f"{WEB}/tasks/gone.yml"], ["blog", "wiki"]),
                ([f"{WEB}/apps/notes.txt"], ["blog", "wiki"]),  # it is not a manifest
                ([f'{WEB}/files/a "quoted" é\nname'], ["blog", "wiki"]),
                ([f"{MAIL}/apps/mailpit.yml", f"{WEB}/apps/wiki.yml", "README.md"], ["mailpit", "wiki"])):
            with self.subTest(changed):
                self.assertEqual(affected(changed, FILES), apps)
