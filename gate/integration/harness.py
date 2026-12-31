"""A guest in a temporary directory, on which the installed `rack` runs as a program, with the real Ansible.

Docker and Mailpit are docker.py and mailpit.py next to this file: community.docker calls a program, so a class can't
stand in for it. GitHub and Docker Hub are fake.web.Web behind a real HTTP server.
"""
import base64
import contextlib
import json
import os
import random
import shutil
import signal
import smtplib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fake.web import Web

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = Path(sys.prefix).parent  # gate/python.py built it, and this Python is its own
IMAGE = "docker.io/axllent/mailpit"
MAILPIT = "ansible/roles/email-testing/mailpit"
PASSWORD = "admin:pa$$w'ord-9\"x"


class Upstream(Web):
    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    status, answer = 200, outer.open(outer.url + self.path, self.headers)
                except urllib.error.HTTPError as error:
                    status, answer = error.code, error
                body = answer.read()
                self.send_response(status)
                for name, value in {**answer.headers, "Content-Length": str(len(body))}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        super().__init__()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def free_port():
    """A port below those the system gives out by itself, so that no other test's connection takes it."""
    while True:
        port = random.randrange(15000, 32000)
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port


class Guest:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labrack-gate-")
        self.root, self.upstream = Path(self.temp.name).resolve(), Upstream()
        self.opt = self.root / "opt/labrack"
        self.engine = self.opt / "engine/v0.1.0"
        for name in ("bin", "ansible"):
            shutil.copytree(ROOT / name, self.engine / name, ignore=shutil.ignore_patterns("__pycache__"))
        manifest = self.engine / MAILPIT / "apps/mailpit.yml"
        manifest.write_text(manifest.read_text().replace("timeout: 60", "timeout: 3"))
        (self.opt / "runtime").mkdir()
        (self.opt / "runtime" / RUNTIME.name).symlink_to(RUNTIME)
        self.shim = self.root / "usr/local/bin/rack"
        self.shim.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "bin/rack", self.shim)
        self.docker = self.root / "fake-docker"
        (self.docker / "bin").mkdir(parents=True)
        self.registry, self.ports = [], {}
        for name in ("broken", "faults", "registry"):
            self.set(name, [])
        self.unfinished = self.docker / "unfinished"  # while it exists, the installation of Docker was cut off
        for name, script in (
                ("docker", f'''[ ! -e "{self.unfinished}" ] || [ "$*" = "compose version" ] || exit 1
exec "{sys.executable}" "{Path(__file__).with_name("docker.py")}" "$@"'''),
                ("dpkg", f'''case "$*" in
  --audit) [ ! -e "{self.unfinished}" ] || echo " docker.io  Linux container runtime" ;;
  "--configure -a") rm -f "{self.unfinished}" ;;
  *) exit 2 ;;
esac''')):
            wrapper = self.docker / "bin" / name
            wrapper.write_text(f"#!/bin/sh\n{script}\n")
            wrapper.chmod(0o755)
        (self.root / "tmp").mkdir()
        self.env = {
            "PATH": f"{self.docker / 'bin'}:{os.environ['PATH']}", "HOME": str(self.root / "root"), "LANG": "C.UTF-8",
            "TMPDIR": str(self.root / "tmp"), "LABRACK_PREFIX": str(self.root), "FAKE_DOCKER": str(self.docker),
            "LABRACK_GITHUB_API": self.upstream.url, "LABRACK_DOCKER_HUB": self.upstream.url}

    def close(self):
        """End every process of this guest: containers, and what a killed rack left running."""
        mark = f"LABRACK_PREFIX={self.root}".encode()
        for path in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if mark in path.read_bytes().split(b"\0"):
                    os.kill(int(path.parent.name), signal.SIGKILL)
        self.run("docker", "fake-end")
        self.upstream.close()
        self.temp.cleanup()

    def set(self, name, value):
        """Change what the fake docker reads: broken, faults or registry."""
        new = self.docker / f"{name}.new"
        new.write_text(json.dumps(value))
        new.rename(self.docker / f"{name}.json")

    def publish(self, *tags):
        """Release Mailpit versions, with their images."""
        self.upstream.releases("axllent/mailpit", list(tags))
        for tag in tags:
            self.registry.append(f"{IMAGE}:{tag}@{self.upstream.image(tag)}")
        self.set("registry", self.registry)

    def run(self, *command, **options):
        return subprocess.run([str(part) for part in command], env=self.env, text=True,
                              **{"stdout": subprocess.PIPE, "stderr": subprocess.PIPE} | options)

    def rack(self, verb, instance="default", *args, app="mailpit", **options):
        return self.run(self.shim, verb, "--app", app, "--instance", instance, *args, **options)

    def start(self, *args):
        """Run rack in the background, with its output in a file: a pipe would stay open in what it leaves behind."""
        with open(self.root / "output", "w") as output:
            return subprocess.Popen([str(self.shim), *map(str, args)], env=self.env, stdout=output, stderr=output)

    def dir(self, instance="default", app="mailpit"):
        return self.opt / "apps" / app / instance

    def state(self, instance="default", app="mailpit"):
        return json.loads((self.dir(instance, app) / "state.json").read_text())

    def operation(self, instance="default"):
        try:
            return self.state(instance).get("pending_operation") or {}
        except FileNotFoundError:
            return {}

    def settings(self, instance="default", secrets=None, app="mailpit", **settings):
        """Stage settings.yml as `labrack` does, on ports that are free."""
        ports = self.ports.setdefault(instance, {"http_port": free_port(), "smtp_port": free_port()})
        directory = self.dir(instance, app)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "settings.yml").write_text(json.dumps(ports | settings, ensure_ascii=False))
        if secrets is not None:
            (directory / "secrets.yml").write_text(json.dumps(secrets))

    def send(self, subject, instance="default"):
        with smtplib.SMTP("127.0.0.1", self.ports[instance]["smtp_port"], timeout=5) as smtp:
            smtp.sendmail("from@example.com", "to@example.com", f"Subject: {subject}\r\n\r\nhello")

    def app(self, instance="default", password=None):
        """What the running app says about itself, or None when nothing answers or it wants the password."""
        request = urllib.request.Request(f"http://127.0.0.1:{self.ports[instance]['http_port']}/")
        if password:
            request.add_header("Authorization", "Basic " + base64.b64encode(password.encode()).decode())
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return json.load(answer)
        except OSError:
            return None

    def containers(self, project):
        found = json.loads((self.docker / "state.json").read_text())["containers"]
        return [container for container in found.values() if container["project"] == project]

    def calls(self):
        return (self.docker / "calls.log").read_text()

    def logs(self):
        return list((self.root / "var/log/labrack").rglob("*.log"))


def wait_for(condition, what, seconds=60):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)
