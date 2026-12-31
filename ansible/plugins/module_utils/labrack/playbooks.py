"""Running a playbook with the Ansible that an engine brings."""
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import NamedTuple

from . import runtime, state


class Run(NamedTuple):
    """How a playbook ended: its exit code, its failures and custom stats, or None for both when it didn't get as far
    as reporting them, and what it printed, unless that went to a log."""
    code: int
    result: dict | None
    output: str


class Ansible:
    """ansible-playbook, and the runtime that it needs."""

    def __init__(self, web):
        self.web = web

    def ensure(self, engine):
        """Build the engine's runtime if it isn't there."""
        runtime.ensure(engine, self.web)

    def run(self, engine, playbook, variables, log=None, operation=None, relayed=False):
        """Run a playbook to its end, for an operation's ID, which every program it starts carries.

        With a log, it prints to this process's output. Ansible stops when it can't print, so `relayed` puts a pipe in
        between, for a run that has to reach its end.
        """
        with tempfile.TemporaryDirectory(prefix="rack-") as work:
            work = Path(work)
            (work / "vars.yml").write_text(untemplated(variables))
            env = {**os.environ, "ANSIBLE_CONFIG": str(engine / "ansible/ansible.cfg"),
                   "ANSIBLE_COLLECTIONS_PATH": str(runtime.path(engine) / "collections"),
                   "ANSIBLE_HOME": str(work / "home"), "ANSIBLE_LOCAL_TEMP": str(work / "local"),
                   "ANSIBLE_REMOTE_TEMP": str(work / "remote"), "LABRACK_RESULT": str(work / "result.json"),
                   "PYTHONDONTWRITEBYTECODE": "1", "PYTHONWARNINGS": "ignore"}
            env.pop("ANSIBLE_LOG_PATH", None)
            if operation:
                env[state.MARK] = operation
            if log:
                env["ANSIBLE_LOG_PATH"] = str(log)
            command = [str(runtime.python(engine)), "-m", "ansible", "playbook", "-e", f"@{work / 'vars.yml'}",
                       str(engine / f"ansible/playbooks/{playbook}.yml")]
            streams, relays = {}, []
            if not log:
                streams = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
            elif relayed:
                streams = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
            child = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, start_new_session=True, **streams)
            if log and relayed:
                relays = [threading.Thread(target=relay, args=pair, daemon=True)
                          for pair in ((child.stdout, sys.stdout), (child.stderr, sys.stderr))]
            try:
                for thread in relays:
                    thread.start()
                output = None if relays else child.communicate()[0]
                child.wait()
                for thread in relays:
                    thread.join(10)  # what the run left behind could keep its output open
            except BaseException:
                child.kill()
                child.wait()
                raise
            try:
                result = json.loads((work / "result.json").read_text())
            except (OSError, ValueError):
                result = None
            return Run(child.returncode, result, (output or b"").decode(errors="replace").strip())


def relay(source, target):
    """Pass on what a program prints. The program doesn't notice when that can't be written."""
    with source:
        while data := source.read1():
            with contextlib.suppress(OSError):
                while data:
                    data = data[os.write(target.fileno(), data):]


def untemplated(variables):
    """Playbook variables as one YAML value marked !unsafe: Ansible never treats a string in it as a template.

    The mark is on the whole, because on a single string it makes Ansible ignore the quotes: "1.10" becomes 1.1.
    """
    text = json.dumps(variables, ensure_ascii=False)
    # JSON's own escapes for a character like an emoji are two halves, which YAML refuses.
    return "!unsafe " + re.sub(r"[^ -~]", lambda match: f"\\U{ord(match[0]):08x}", text) + "\n"
