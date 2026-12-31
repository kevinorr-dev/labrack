"""The Ansible an engine runs on: a venv and collections, both from pinned digests.

It lives in /opt/labrack/runtime/<key>, where the key covers every pin and the Python version. Engines with the same
pins share one, and a Python upgrade in the guest gets a new one instead of a broken one.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys

from . import Failure, fetch, paths, state

PINS = ("ansible/engine.json", "ansible/requirements.txt", "ansible/collections/manifest.json")


def path(engine):
    key = hashlib.sha256(f"python {sys.version_info[0]}.{sys.version_info[1]}".encode())
    try:
        for name in PINS:
            key.update(hashlib.sha256((engine / name).read_bytes()).digest())
    except OSError as error:
        raise Failure(f"{engine} is not a complete engine: {error}") from None
    return paths.RUNTIMES / key.hexdigest()[:16]


def python(engine):
    return path(engine) / "venv/bin/python"


def is_ready(engine):
    return (path(engine) / "ready").exists()


def ensure(engine, web):
    """Build the runtime if it isn't there. It appears whole or not at all."""
    final = path(engine)
    if is_ready(engine):
        return
    print(f"rack: preparing the Ansible runtime {final}", flush=True)
    part, broken = final.with_name(f".part-{os.getpid()}"), final.with_name(f".broken-{os.getpid()}")
    for leftover in (part, broken):
        shutil.rmtree(leftover, ignore_errors=True)
    downloads = part / "downloads"
    downloads.mkdir(0o755, parents=True)
    env = {**os.environ, "ANSIBLE_HOME": str(part / "home"), "PYTHONWARNINGS": "ignore",
           "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        pip = json.loads((engine / PINS[0]).read_text())["pip"]
        wheel = downloads / pip["url"].rpartition("/")[2]
        fetch.download(web, pip["url"], wheel, pip["sha256"])
        _run([sys.executable, "-m", "venv", "--without-pip", part / "venv"], env)
        venv = part / "venv/bin/python"
        _run([venv, wheel / "pip", "install", "--quiet", "--no-cache-dir", "--no-input", "--disable-pip-version-check",
              "--only-binary", ":all:", "--require-hashes", "-r", engine / PINS[1]], env)
        archives = []
        for item in json.loads((engine / PINS[2]).read_text())["collections"]:
            archives.append(downloads / item["url"].rpartition("/")[2])
            fetch.download(web, item["url"], archives[-1], item["sha256"])
        _run([venv, "-m", "ansible", "galaxy", "collection", "install", "--offline", "--no-deps",
              "-p", part / "collections", *archives], env)
        shutil.rmtree(downloads)
        shutil.rmtree(part / "home", ignore_errors=True)
        (part / "ready").touch()
        os.sync()
        with state.locked(paths.RUNTIMES):
            if is_ready(engine):
                return  # another run finished the same one first, and may be using it
            if os.path.lexists(final):
                final.rename(broken)
            part.rename(final)
            state.sync_dir(paths.RUNTIMES)
    finally:
        for leftover in (part, broken):
            shutil.rmtree(leftover, ignore_errors=True)


def _run(command, env):
    done = subprocess.run([str(part) for part in command], env=env, capture_output=True, text=True)
    if done.returncode:
        raise Failure(f"preparing the Ansible runtime failed: {' '.join(map(str, command[:4]))} ...: "
                      f"{(done.stderr or done.stdout).strip()[-2000:]}")
