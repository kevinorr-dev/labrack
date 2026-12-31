"""The Proxmox node this runs on: `pvesh`, `pct` and `pveam`, one call for each method and no decisions."""
import json
import os
import subprocess
import threading

from . import Failure

ENV = {**os.environ, "LC_ALL": "C.UTF-8"}  # Proxmox reads its arguments, such as the Notes, by the locale


class Proxmox:
    def node(self):
        """This node's name, as Proxmox forms it."""
        return os.uname().nodename.partition(".")[0]

    def architecture(self):
        return {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)

    def get(self, path, **options):
        return json.loads(self._run("pvesh", "get", path, *_flags(options), "--output-format", "json"))

    def set(self, path, **options):
        self._run("pvesh", "set", path, *_flags(options))

    def refresh_templates(self):
        self._run("pveam", "update")

    def download_template(self, storage, template):
        self._run("pveam", "download", storage, template)

    # Guests. `pct` runs each task to its end and gives its exit code.

    def create(self, vmid, template, **options):
        self._run("pct", "create", str(vmid), template, *_flags(options))

    def start(self, vmid):
        self._run("pct", "start", str(vmid))

    def stop(self, vmid):
        self._run("pct", "stop", str(vmid))

    def destroy(self, vmid):
        self._run("pct", "destroy", str(vmid), "--purge", "1")

    def push(self, vmid, source, path, mode="0600"):
        self._run("pct", "push", str(vmid), str(source), path, "--perms", mode)

    def pull(self, vmid, path, target):
        self._run("pct", "pull", str(vmid), path, str(target), "--perms", "0600")

    def exec(self, vmid, command, limit=1 << 20, timeout=900):
        """Run a command in a guest. Returns its exit code and what it printed, which may not exceed `limit` bytes."""
        with subprocess.Popen(self._exec(vmid, command), env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as child:
            late = threading.Timer(timeout, child.kill)
            late.start()
            errors = []
            reader = threading.Thread(target=lambda: errors.append(child.stderr.read()), daemon=True)
            reader.start()
            try:
                output = child.stdout.read(limit + 1)
                if len(output) > limit:
                    raise Failure(f"guest {vmid}: {command[0]} printed more than {limit} bytes")
                code = child.wait()
            except BaseException:
                child.kill()
                raise
            finally:
                late.cancel()
            reader.join(5)
        if late.finished.is_set() and code == -9:
            raise Failure(f"guest {vmid}: {command[0]} did not end within {timeout} seconds")
        return code, output, b"".join(errors).decode(errors="replace").strip()

    def relay(self, vmid, command, write):
        """Run a command in a guest, and give each line it prints to `write`. Returns its exit code."""
        with subprocess.Popen(self._exec(vmid, command), env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as child:
            try:
                for line in child.stdout:
                    write(line.decode(errors="replace"))
                return child.wait()
            except BaseException:
                child.kill()
                raise

    def _exec(self, vmid, command):
        # The guest's own environment, not this node's. Ansible needs a UTF-8 locale.
        return ["pct", "exec", str(vmid), "--keep-env", "0", "--", "env", "-i",
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME=/root", "LANG=C.UTF-8",
                *command]

    def _run(self, *command):
        # A session of its own, so that a Ctrl-C in the terminal reaches only labrack.
        done = subprocess.run(command, env=ENV, stdin=subprocess.DEVNULL, capture_output=True, start_new_session=True)
        if done.returncode:
            detail = (done.stderr or done.stdout).decode(errors="replace").strip()
            raise Failure(f"{' '.join(command[:3])}: {detail or f'exit {done.returncode}'}")
        return done.stdout


def _flags(options):
    return [text for name, value in options.items() for text in (f"--{name.replace('_', '-')}", str(value))]
