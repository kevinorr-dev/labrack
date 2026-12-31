#!/usr/bin/env python3
"""No secret reaches the output or the logs, whatever a playbook does with it."""
import base64
import json
import subprocess
from urllib.parse import quote

import harness

INPUT = "typed-in-9'\"$x"  # a secret that is in no secrets.yml, only in the input of a no_log task
LEAKS = """
- name: Read them the way a careless task would
  ansible.builtin.set_fact:
    leak: "{{ (lookup('ansible.builtin.file', labrack_dir ~ '/secrets.yml') | from_yaml).ui_auth }}"
- name: "A name with {{ leak }}"
  ansible.builtin.debug:
    msg: ["{{ leak }}", "{{ {'json': leak} | to_json }}", "{{ leak | b64encode }}", "{{ leak | urlencode }}"]
- name: Print the file
  ansible.builtin.command: "cat {{ labrack_dir }}/secrets.yml"
- name: Hidden input
  ansible.builtin.command:
    argv: [printf, "%s", "{{ typed }}"]
  no_log: true
- name: Print the hidden input later
  ansible.builtin.debug:
    msg: "again {{ typed }}"
- name: A warning and a failure with it
  ansible.builtin.command:
    argv: [sh, -c, 'echo "$1" >&2; exit 3', sh, "{{ leak }}"]
"""
LOOPS = """
- hosts: localhost
  vars:
    read: "cat INPUTS/"
    hide: true
  tasks:
    - ansible.builtin.debug: {msg: "{{ item }}"}
      loop: ["{{ lookup('pipe', read ~ 'item') }}", "{{ lookup('pipe', read ~ 'short') }}", <number>]
      no_log: true
    - ansible.builtin.debug: {msg: "{{ item }}"}
      with_items: [<with>]
      no_log: true
    - ansible.builtin.debug: {msg: "{{ it.a }} {{ it.b[0].c }}"}
      loop: [{a: <field>, b: [{c: <nested>}]}]
      loop_control: {loop_var: it}
      no_log: true
    - ansible.builtin.command: "true"
      environment: {TOKEN: <env>}
      no_log: true
    - no_log: true
      block:
        - ansible.builtin.debug: {msg: <block>}
    - ansible.builtin.debug: {msg: "{{ item }}"}
      loop: [<maybe>]
      no_log: "{{ hide }}"
    - ansible.builtin.debug: {msg: "x"}
      loop: [<skipped>]
      when: item == 'nothing'
      no_log: true
    - ansible.builtin.include_tasks: INPUTS/nothing.yml
      loop: [<included>]
      no_log: true
    - ansible.builtin.debug: {msg: <literal>}
      no_log: true
    - ansible.builtin.copy: {content: "{{ lookup('pipe', 'od -An -N8 -tx8 /dev/urandom') }}", dest: INPUTS/once}
      no_log: true
    - ansible.builtin.shell: {cmd: "echo {{ item }} > INPUTS/once-in-a-loop"}
      loop: ["{{ lookup('pipe', 'od -An -N8 -tx8 /dev/urandom') }}"]
      no_log: true
    - ansible.builtin.debug: {msg: "{{ item }}"}
      loop: [plain words stay]
      no_log: "{{ not hide }}"
    - name: Print them later
      ansible.builtin.command: "tail -n +1 INPUTS/item INPUTS/short INPUTS/number INPUTS/with INPUTS/field INPUTS/nested
        INPUTS/env INPUTS/block INPUTS/maybe INPUTS/skipped INPUTS/included INPUTS/literal INPUTS/once
        INPUTS/once-in-a-loop"
    - ansible.builtin.debug: {msg: "again {{ lookup('pipe', read ~ item) }}"}
      loop: [item, short, number, with, field, nested, env, block, maybe, skipped, included, literal, once,
             once-in-a-loop]
"""


def forms(value):
    raw = value.encode()
    return {value, json.dumps(value)[1:-1], base64.b64encode(raw).decode(), quote(raw), quote(raw, safe=""),
            repr(value)[1:-1]}


class Masking(harness.GuestCase):
    def hides(self, text, *secrets):
        for form in {form for secret in secrets for form in forms(secret)}:
            self.assertNotIn(form, text)

    def leaky(self):
        """Make the installed engine's role print its secrets, and then fail with one."""
        role = self.guest.engine / "ansible/roles/email-testing/mailpit"
        with open(role / "tasks/main.yml", "a") as file:
            file.write(LEAKS)
        (role / "defaults/main.yml").write_text((role / "defaults/main.yml").read_text()
                                                + f"typed: {json.dumps(INPUT)}\n")

    def test_a_playbook_that_prints_secrets(self):
        self.leaky()
        self.guest.publish("v1.0.0")
        self.guest.settings(secrets={"ui_auth": harness.PASSWORD})
        done = self.fails(self.guest.rack("install", "--app", "mailpit"), "A warning and a failure with it")
        logs = [path.read_text() for path in (self.guest.root / "var/log/labrack/mailpit/default").iterdir()]
        self.assertTrue(logs)
        for text in (done.stdout, *logs):
            self.assertIn("A name with", text)
            self.assertIn("Print the hidden input later", text)
            self.assertIn("$REDACTED$", text)
        self.hides(done.stdout + done.stderr + "".join(logs), harness.PASSWORD, INPUT)
        self.assertIn("$REDACTED$", done.stderr)

    def test_an_update_and_a_restore(self):
        self.install("v1.0.0", secrets={"ui_auth": harness.PASSWORD})
        bundle = self.guest.root / "b.tar.zst"
        text = self.ok(self.guest.rack("backup", "--output", bundle))
        self.guest.settings(secrets={"ui_auth": "other:pass-word-2"})
        self.guest.publish("v2.0.0", "v1.0.0")
        for command in (["install"], ["update", "--app-only"], ["restore", bundle], ["status"]):
            done = self.guest.rack(*command)
            text += self.ok(done) + done.stderr
        logs = list((self.guest.root / "var/log/labrack/mailpit/default").iterdir())
        self.assertGreaterEqual(len(logs), 5)
        self.hides(text + "".join(path.read_text() for path in logs), harness.PASSWORD, "other:pass-word-2")
        self.assertEqual({path.stat().st_mode & 0o777 for path in logs}, {0o600})

    def playbook(self, *options, text=None):
        """Run a leaking playbook through ansible.cfg as a person would, without rack."""
        book, log = self.guest.engine / "ansible/playbooks/leak.yml", self.guest.root / "run.log"
        book.write_text(text or "- hosts: localhost\n  tasks:\n    - ansible.builtin.command: "
                        f"cat {self.guest.dir() / 'secrets.yml'}\n")
        done = subprocess.run(
            [harness.PYTHON, "-m", "ansible", "playbook", *options, book], capture_output=True, text=True,
            env=self.guest.env | {"ANSIBLE_CONFIG": str(self.guest.engine / "ansible/ansible.cfg"),
                                  "ANSIBLE_LOG_PATH": str(log), "ANSIBLE_HOME": str(self.guest.root / "home")})
        return done, done.stdout + done.stderr + (log.read_text() if log.exists() else "")

    def test_ansible_cfg_alone_masks_at_every_verbosity(self):
        self.guest.settings(secrets={"ui_auth": harness.PASSWORD})
        for verbosity in ("-v", "-vvvv"):
            done, text = self.playbook(verbosity)
            self.assertEqual(done.returncode, 0, text)
            self.assertIn("$REDACTED$", text)
            self.hides(text, harness.PASSWORD)

    def test_every_input_of_a_no_log_task(self):
        """Each input as the task got it. Later tasks print what those were, from files the test wrote or they did."""
        inputs = self.guest.root / "inputs"
        inputs.mkdir()
        values = {"item": "loop-token-4711", "short": "q7Z", "number": 90210, "with": "with-token-1", "field": "Xy9",
                  "nested": "nested-token-5", "env": "env-token-6", "block": "block-token-7", "maybe": "maybe-token-8",
                  "skipped": "skipped-token-9", "included": "included-token-10", "literal": "k3W"}
        for name, value in values.items():
            (inputs / name).write_text(str(value))
        (inputs / "nothing.yml").write_text("- ansible.builtin.meta: noop\n")
        text = LOOPS.replace("INPUTS", str(inputs))
        for name, value in values.items():
            text = text.replace(f"<{name}>", str(value))
        done, _ = self.playbook("-v", text=text)
        log = (self.guest.root / "run.log").read_text()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        once = [(inputs / name).read_text().strip() for name in ("once", "once-in-a-loop")]
        self.assertTrue(all(once))
        for output in (done.stdout, log):
            self.assertIn("plain words stay", output)
            later = output.partition("Print them later")[2]
            self.assertGreaterEqual(later.count("$REDACTED$"), len(values) + len(once))
            for name, value in [*values.items(), *enumerate(once)]:
                with self.subTest(name):
                    self.assertNotIn(str(value), output)

    def test_secrets_that_cannot_be_read_stop_the_run(self):
        self.guest.settings(secrets={})
        (self.guest.dir() / "secrets.yml").write_text(f"ui_auth: [{harness.PASSWORD}")
        done, text = self.playbook("-v")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("refusing to run without masking", text)
        self.hides(text, harness.PASSWORD)


if __name__ == "__main__":
    harness.main()
