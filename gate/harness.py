"""A guest without root, Docker or the internet: the real rack, engine and Ansible in a temporary directory.

`Guest` lays out /opt/labrack, /usr/local/bin/rack and /var/log/labrack under LABRACK_PREFIX, with this checkout as an
installed engine, gate/fake/docker.py as `docker`, and `Upstream` as GitHub and Docker Hub.

Importing this moves the suite into the engine's own runtime, so a suite needs only python3 to start. `main()` runs the
suite's tests in parallel, each in a process of its own.
"""
import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import random
import re
import shutil
import signal
import smtplib
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = Path(os.environ.get("LABRACK_GATE_CACHE") or
             Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "labrack-gate")
IMAGE = "docker.io/axllent/mailpit"
PASSWORD = "admin:pa$$w'ord-9\"x"


def prepare():
    """Build this checkout's Ansible runtime once, with the engine's own command. Returns its directory."""
    done = subprocess.run(["python3", str(ROOT / "bin/rack-engine"), "prepare"], capture_output=True, text=True,
                          env={**os.environ, "LABRACK_PREFIX": str(CACHE)})
    if done.returncode:
        raise SystemExit(f"the Ansible runtime can't be prepared: {done.stderr}")
    return Path(done.stdout.strip().rpartition(" ")[2])


RUNTIME = prepare()
PYTHON = RUNTIME / "venv/bin/python"
if Path(sys.prefix) != RUNTIME / "venv":
    sys.stdout.flush()
    os.execv(PYTHON, [str(PYTHON), *sys.argv])
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "ansible/plugins/module_utils"))


def main():
    """Run the tests named on the command line, or all of the suite's, each in its own process."""
    if len(sys.argv) > 1:
        unittest.main()
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules["__main__"])
    names = [test.id().removeprefix("__main__.") for group in suite for test in group]

    def run(name):
        started = time.monotonic()
        done = subprocess.run([sys.executable, sys.argv[0], name], capture_output=True, text=True)
        return name, done, time.monotonic() - started

    failed = 0
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        for name, done, seconds in pool.map(run, names):
            print(f"{'FAIL' if done.returncode else 'ok'}  {name} ({seconds:.0f}s)", flush=True)
            if done.returncode:
                failed += 1
                print(done.stdout + done.stderr, flush=True)
    print(f"{len(names)} tests, {failed} failed")
    sys.exit(bool(failed) or not names)


def copy_engine(target):
    """This checkout as an unpacked engine release."""
    for name in ("bin", "ansible"):
        shutil.copytree(ROOT / name, target / name, ignore=shutil.ignore_patterns("__pycache__"))
    manifest = target / "ansible/roles/email-testing/mailpit/apps/mailpit.yml"
    manifest.write_text(manifest.read_text().replace("timeout: 60", "timeout: 3"))
    return target


def add_mount_app(engine):
    """Add an app `notes` that uses a host directory outside its instance, which Mailpit does not."""
    source, role = engine / "ansible/roles/email-testing/mailpit", engine / "ansible/roles/test/notes"
    shutil.copytree(source, role)
    text = (role / "apps/mailpit.yml").read_text()
    (role / "apps/mailpit.yml").unlink()
    (role / "apps/notes.yml").write_text(text.replace("settings:\n", """settings:
  library:
    type: path
    default: ""
    description: Directory with the notes
""", 1))
    template = role / "templates/docker-compose.yml.j2"
    template.write_text(template.read_text().replace("    volumes:\n", """    volumes:
      - type: bind
        source: {{ labrack_settings.library | compose_string }}
        target: /library
""", 1))


class Upstream:
    """GitHub's API and Docker Hub's, serving what a test publishes. `requests` lists every path asked for."""

    def __init__(self):
        self.answers, self.requests = {}, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append(self.path)
                status, headers, body = outer.answers.get(self.path, (404, {}, b'{"message": "Not Found"}'))
                if self.path.startswith("/v2/") and self.headers.get("Authorization") != "Bearer fixture":
                    status, body = 401, b"{}"
                    headers = {"WWW-Authenticate": f'Bearer realm="{outer.url}/token",service="fixture",scope="pull"'}
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.put("/token?service=fixture&scope=pull", {"token": "fixture"})

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def put(self, path, body, status=200, **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answers[path] = (status, {name.replace("_", "-"): value for name, value in headers.items()}, body)
        return "sha256:" + hashlib.sha256(body).hexdigest()

    def releases(self, repository, *pages):
        """Publish pages of releases. A release is a tag, or a dict over the defaults of one."""
        for number, page in enumerate(pages, 1):
            path = f"/repos/{repository}/releases?per_page=100"
            headers = {"Link": f'<{self.url}{path}&page={number + 1}>; rel="next"'} if number < len(pages) else {}
            body = []
            for item in page:
                item = {"tag_name": item} if isinstance(item, str) else item
                body.append({"id": item["tag_name"], "draft": False, "prerelease": False, "assets": [], **item})
            self.put(path if number == 1 else f"{path}&page={number}", body, **headers)

    def image(self, tag, name="axllent/mailpit", platforms=("linux/amd64", "linux/arm64"), size=1000,
              **claims):
        """Publish an image with one layer of that size. Returns its digest.

        The sizes are the true ones, unless config_size or manifest_size is given.
        A platform is os/architecture[/variant], or a pair of what the index says and what the image's config says.
        """
        def described(platform):
            return dict(zip(("os", "architecture", "variant"), platform.split("/"), strict=False))

        def blob(kind, value):
            body = json.dumps(value).encode()
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            self.put(f"/v2/{name}/{kind}/{digest}", body)
            return digest, len(body)
        manifests = []
        for number, platform in enumerate(platforms):
            stated, actual = (platform, platform) if isinstance(platform, str) else platform
            config, length = blob("blobs", {"for": f"{tag} {number}", **described(actual)})
            layer = {"digest": "sha256:" + hashlib.sha256(tag.encode()).hexdigest(), "size": size}
            digest, length = blob("manifests", {"config": {"digest": config,
                                                           "size": claims.get("config_size", length)},
                                                "layers": claims.get("layers", [layer])})
            manifests.append({"digest": digest, "size": claims.get("manifest_size", length),
                              "platform": described(stated)})
        index = json.dumps({"tag": tag, "manifests": manifests}).encode()
        digest = "sha256:" + hashlib.sha256(index).hexdigest()
        self.put(f"/v2/{name}/manifests/{tag}", index, Docker_Content_Digest=digest)
        return digest

    def config_size(self, tag, name="axllent/mailpit"):
        """What the first platform's image config adds to the download of a published image."""
        [size] = [len(answer[2]) for path, answer in self.answers.items()
                  if path.startswith(f"/v2/{name}/blobs/") and f'"{tag} 0"'.encode() in answer[2]]
        return size

    def engine(self, tag, change=lambda tree: None):
        """Publish this checkout, with a change, as a Labrack release."""
        with tempfile.TemporaryDirectory() as work:
            tree = copy_engine(Path(work) / "tree")
            change(tree)
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as tar:
                for path in sorted(tree.iterdir()):
                    tar.add(path, path.name)
        archive, digest = f"labrack-{tag}.tar.gz", hashlib.sha256(data.getvalue()).hexdigest()
        files = {archive: data.getvalue(), "SHA256SUMS": f"{digest}  {archive}\n".encode()}
        for name, content in files.items():
            self.put(f"/{tag}/{name}", content)
        return {"tag_name": tag, "assets": [
            {"name": name, "browser_download_url": f"{self.url}/{tag}/{name}", "size": len(content)}
            for name, content in files.items()]}


def free_port():
    """A port below those the system gives out by itself, so that no other test's connection takes it."""
    while True:
        port = random.randrange(15000, 32000)
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port


class Guest:
    def __init__(self, upstream, release="v0.1.0"):
        self.temp = tempfile.TemporaryDirectory(prefix="labrack-gate-")
        self.root, self.upstream = Path(self.temp.name).resolve(), upstream
        self.opt = self.root / "opt/labrack"
        self.engine = copy_engine(self.opt / "engine" / release)
        (self.opt / "runtime").mkdir()
        (self.opt / "runtime" / RUNTIME.name).symlink_to(RUNTIME)
        self.shim = self.root / "usr/local/bin/rack"
        self.shim.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "bin/rack", self.shim)
        self.docker = self.root / "fake-docker"
        (self.docker / "bin").mkdir(parents=True)
        self.registry, self.ports = [], {}
        self.set("broken", [])
        self.set("faults", [])
        self.set("registry", self.registry)
        wrapper = self.docker / "bin/docker"
        wrapper.write_text(f'#!/bin/sh\nexec "{PYTHON}" "{ROOT}/gate/fake/docker.py" "$@"\n')
        zstd = self.docker / "bin/zstd"  # a file named zstd-hang or zstd-fail makes writing a bundle do that
        zstd.write_text(f'''#!/bin/sh
case "$*" in *-T0*)
  [ -e "{self.docker}/zstd-hang" ] && exec sleep 600
  [ -e "{self.docker}/zstd-fail" ] && {{ echo "forced zstd failure" >&2; exit 1; }};;
esac
exec {shutil.which("zstd")} "$@"
''')
        for script in (wrapper, zstd):
            script.chmod(0o755)
        (self.root / "tmp").mkdir()
        self.env = {
            "PATH": f"{self.docker / 'bin'}:{os.environ['PATH']}", "HOME": str(self.root / "root"), "LANG": "C.UTF-8",
            "TMPDIR": str(self.root / "tmp"), "LABRACK_PREFIX": str(self.root), "FAKE_DOCKER": str(self.docker),
            "LABRACK_GITHUB_API": upstream.url, "LABRACK_DOCKER_HUB": upstream.url}

    def close(self):
        """End every process of this guest: containers, and what a killed rack left running."""
        mark = f"LABRACK_PREFIX={self.root}".encode()
        for path in Path("/proc").glob("[0-9]*/environ"):
            with contextlib.suppress(OSError):
                if mark in path.read_bytes().split(b"\0"):
                    os.kill(int(path.parent.name), signal.SIGKILL)
        self.run("docker", "fake-end")
        self.temp.cleanup()

    def set(self, name, value):
        """Change what the fake docker reads: broken, faults or registry."""
        (self.docker / f"{name}.json").write_text(json.dumps(value))

    def publish(self, *tags, **options):
        """Release Mailpit versions, in the order given, with their images."""
        self.upstream.releases("axllent/mailpit", list(tags))
        for tag in tags:
            self.registry.append(f"{IMAGE}:{tag}@{self.upstream.image(tag, **options)}")
        self.set("registry", self.registry)

    def run(self, *command, **options):
        return subprocess.run([str(part) for part in command], env=self.env, capture_output=True, text=True, **options)

    def rack(self, *args, **options):
        return self.run(self.shim, *args, **options)

    def start(self, *args):
        """Run rack in the background, with its output in `output`: a pipe would stay open in what it leaves behind."""
        self.output = self.root / "output"
        with open(self.output, "w") as output:
            return subprocess.Popen([str(self.shim), *args], env=self.env, stdout=output, stderr=output)

    def dir(self, instance="default", app="mailpit"):
        return self.opt / "apps" / app / instance

    def state(self, instance="default"):
        return json.loads((self.dir(instance) / "state.json").read_text())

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

    def containers(self):
        return json.loads((self.docker / "state.json").read_text())["containers"]

    def operation(self, instance="default"):
        try:
            return self.state(instance).get("pending_operation") or {}
        except FileNotFoundError:
            return {}

    def calls(self):
        return (self.docker / "calls.log").read_text()

    def bundles(self, pattern="*", instance="default", app="mailpit"):
        return sorted((self.dir(instance, app) / "backups").glob(pattern))

    def tree(self):
        """Every file of the guest that rack may change, with its content, to compare before and after."""
        found = {}
        for top in (self.opt / "apps", self.opt / "engine", self.root / "usr", self.root / "var", self.root / "tmp",
                    self.root / "root"):
            for path in top.rglob("*") if top.exists() else []:
                status = path.lstat()
                content = path.read_bytes() if path.is_file() and not path.name.endswith(("-shm", "-wal")) else None
                found[str(path)] = (status.st_mode, content)
        return found


class GuestCase(unittest.TestCase):
    """One guest for each test."""
    maxDiff = None

    def setUp(self):
        self.upstream = Upstream()
        self.addCleanup(self.upstream.close)
        self.guest = Guest(self.upstream)
        self.addCleanup(self.guest.close)

    def engine(self):
        """The installed rack-engine as a module, for a test that acts between two of its steps."""
        for name in [name for name in sys.modules if name.partition(".")[0] == "labrack"]:
            del sys.modules[name]
        self.enterContext(unittest.mock.patch.dict(os.environ, self.guest.env))
        self.addCleanup(os.umask, os.umask(0o077))
        path = str(self.guest.engine / "bin/rack-engine")
        spec = importlib.util.spec_from_loader("rack_engine", importlib.machinery.SourceFileLoader("rack_engine", path))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def command(self, engine, *args, inst=None):
        """Run a command of that module in this process, as main() does after it has found the instance."""
        args = engine.arguments().parse_args([str(arg) for arg in args])
        return args.run(inst or engine.Instance("mailpit", "default"), args)

    def ok(self, done):
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def fails(self, done, *texts):
        self.assertNotEqual(done.returncode, 0, done.stdout)
        for text in texts:
            self.assertIn(text, done.stderr, done.stdout)
        return done

    def install(self, version="v1.0.0", instance="default", **settings):
        self.guest.publish(version)
        self.guest.settings(instance, **settings)
        self.ok(self.guest.rack("install", "--app", "mailpit", "--instance", instance))

    def wait_for(self, condition, what, seconds=60):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, f"timed out waiting for {what}")
            time.sleep(0.02)

    def leaves_nothing_behind(self, instance="default"):
        """No partial bundle, staging directory or temporary file is left in the instance."""
        left = [path.name for path in self.guest.dir(instance).rglob("*")
                if path.name.startswith(".") or path.name.endswith((".part", ".tmp"))]
        self.assertEqual(left, [])

    def serves(self, version, *messages):
        self.wait_for(self.guest.app, "the app to answer", 10)
        self.assertEqual({key: (self.guest.app() or {}).get(key) for key in ("version", "messages")},
                         {"version": version, "messages": list(messages)})

    def settled(self, version, engine="v0.1.0"):
        """The instance is in a finished state on this version, and stays on it over a reboot."""
        state = self.guest.state()
        self.assertEqual({key: state.get(key) for key in ("status", "app_version", "engine_release",
                                                          "pending_operation")},
                         {"status": "installed", "app_version": version, "engine_release": engine,
                          "pending_operation": None})
        self.assertIn(state["artifacts"]["mailpit"]["digest"],
                      next(iter(self.guest.containers().values()))["image"])
        self.leaves_nothing_behind()
        self.guest.run("docker", "fake-reboot")
        self.wait_for(lambda: self.guest.app(), "the app after a reboot", 10)
        self.assertEqual(self.guest.app()["version"], version)


def unbundled(path):
    """A bundle's entries, as {name: content}, with None for what is not a file."""
    data = subprocess.run(["zstd", "-dcq", str(path)], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {member.name: tar.extractfile(member).read() if member.isreg() else None for member in tar}


def rebundled(source, target, change=lambda meta: None, extra=None, replace=None):
    """Copy a bundle with bundle.json changed, files replaced, and extra files added, which it lists as it should.

    An extra file whose content is None is a directory.
    """
    data = io.BytesIO(subprocess.run(["zstd", "-dcq", str(source)], capture_output=True, check=True).stdout)
    out = io.BytesIO()

    def add(tar, info, content):
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    with tarfile.open(fileobj=data) as old, tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as new:
        for member in old:
            if member.name in (replace or {}):
                add(new, member, replace[member.name])
                continue
            if member.name != "bundle.json":
                new.addfile(member, old.extractfile(member))
                continue
            meta = json.loads(old.extractfile(member).read())
            for name, content in (extra or {}).items():
                if content is None:
                    info = tarfile.TarInfo(name)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    new.addfile(info)
                    meta["entries"][name] = {"type": "dir"}
                    continue
                add(new, tarfile.TarInfo(name), content)
                meta["entries"][name] = {"type": "file", "size": len(content),
                                         "sha256": hashlib.sha256(content).hexdigest()}
            change(meta)
            add(new, member, json.dumps(meta).encode())
    target.write_bytes(subprocess.run(["zstd", "-qc"], input=out.getvalue(), capture_output=True, check=True).stdout)
    return target
