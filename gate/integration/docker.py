"""A stand-in for the docker command, for a machine without Docker. gate/fake/docker.py is the engine's own interface.

It keeps containers and images in $FAKE_DOCKER/state.json and runs each container of the Mailpit image as
mailpit.py, on the real ports and the real data directory, so what the engine did shows in how the app
behaves. It knows the commands the engine and community.docker use, and fails on any other.

$FAKE_DOCKER/faults.json is a list of {"match": <regex on the arguments>, "do": "fail" or "hang"}, each optionally with
"stage", to act only while a pending operation is in that stage. Every call is added to calls.log.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import yaml

HOME = Path(os.environ["FAKE_DOCKER"])
PROJECT = "com.docker.compose.project"


def fail(message):
    sys.exit(f"Error response from daemon: {message}")


@contextlib.contextmanager
def daemon():
    """The state, locked and saved, as the real daemon would keep it."""
    with open(HOME / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = HOME / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {"containers": {}, "images": []}
        try:
            yield state
        finally:
            path.with_suffix(".new").write_text(json.dumps(state, indent=1))
            path.with_suffix(".new").rename(path)


def alive(container):
    try:
        return Path(f"/proc/{container['pid']}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (OSError, TypeError):
        return False


def taken(port):
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", int(port))) == 0


def start(container):
    container["wanted"] = True
    if alive(container):
        return
    for port in container["ports"]:
        if taken(port):
            fail(f"Bind for 0.0.0.0:{port} failed: port is already allocated")
    with open(HOME / "containers.log", "ab") as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).with_name("mailpit.py")), json.dumps(container)],
                                 env={"FAKE_DOCKER": str(HOME)}, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, cwd="/")
    container["pid"] = child.pid


def halt(container):
    if alive(container):
        os.kill(container["pid"], signal.SIGTERM)
        # A dead process's last thread can hold its ports for a moment longer.
        while alive(container) or any(map(taken, container["ports"])):
            time.sleep(0.01)
    container["pid"] = None


def stop(container):
    container["wanted"] = False
    halt(container)


def find(state, name):
    for container in state["containers"].values():
        if name in (container["name"], container["id"]):
            return container
    fail(f"No such container: {name}")


def pull(state, args):
    reference = args[-1]
    known = json.loads((HOME / "registry.json").read_text())
    if reference not in known:
        fail(f"manifest for {reference} not found")
    if reference not in state["images"]:
        state["images"].append(reference)
    print(reference)


def expand(value):
    """What Compose does with $ in a value: $$ is a literal one, and anything else is a variable."""
    if isinstance(value, dict):
        return {key: expand(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand(item) for item in value]
    if isinstance(value, str):
        if "$" in value.replace("$$", ""):
            sys.exit(f"invalid interpolation format: {value!r}")
        return value.replace("$$", "$")
    return value


def compose(state, args):
    options = {}
    while args and args[0].startswith("--"):
        options.setdefault(args[0], []).append(args[1])
        args = args[2:]
    command, *flags = args
    if command == "version":
        print(json.dumps({"version": "2.26.1"}))
        return
    project = options["--project-name"][0]
    mine = {name: c for name, c in state["containers"].items() if c["project"] == project}
    if command == "ps":
        for c in mine.values():
            print(json.dumps({"ID": c["id"], "Name": c["name"], "Image": c["image"], "Service": c["service"],
                              "State": "running" if alive(c) else "exited", "Labels": f"{PROJECT}={project}"}))
    elif command == "images":
        print("[]")
    elif command == "stop":
        for c in mine.values():
            stop(c)
            print(f" Container {c['name']}  Stopped", file=sys.stderr)
    elif command == "up":
        file = Path(options["--project-directory"][0]) / options["--file"][0]
        for service, spec in expand(yaml.safe_load(file.read_text()))["services"].items():
            up(state, project, service, spec, "--no-start" in flags)
    else:
        sys.exit(f"fake docker: compose {command} is not implemented")


def up(state, project, service, spec, no_start):
    if spec["image"] not in state["images"]:
        fail(f"{spec['image']} is not in the local images")
    name = f"{project}-{service}-1"
    config = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    old = state["containers"].get(name)
    if not old or old["config"] != config:
        if old:
            halt(old)
            print(f" Container {name}  Recreated", file=sys.stderr)
        for volume in spec["volumes"]:
            if not Path(volume["source"]).exists():
                fail(f"invalid mount config: bind source path does not exist: {volume['source']}")
        state["containers"][name] = {
            "name": name, "id": hashlib.sha256(f"{name}{time.time()}".encode()).hexdigest()[:12], "project": project,
            "service": service, "image": spec["image"], "restart": spec["restart"], "config": config, "pid": None,
            "environment": spec["environment"], "ports": [port.split(":")[0] for port in spec["ports"]],
            "volumes": {volume["target"]: volume["source"] for volume in spec["volumes"]}, "wanted": False}
    if not no_start:
        print(f" Container {name}  Starting", file=sys.stderr)
        start(state["containers"][name])
        print(f" Container {name}  Started", file=sys.stderr)


def ps(state, args):
    everything = "--all" in args
    wanted = next(arg.partition(f"label={PROJECT}=")[2] for arg in args if arg.startswith("label="))
    for c in state["containers"].values():
        if c["project"] == wanted and (everything or alive(c)):
            print(c["id"] if "--quiet" in args else c["name"])


def stages():
    for path in Path(os.environ["LABRACK_PREFIX"]).glob("opt/labrack/apps/*/*/state.json"):
        yield (json.loads(path.read_text()).get("pending_operation") or {}).get("stage")


def main(args):
    text = " ".join(args)
    with open(HOME / "calls.log", "a") as log:
        log.write(text + "\n")
    if args[:1] == ["--host"]:
        args = args[2:]
    faults = HOME / "faults.json"
    for fault in json.loads(faults.read_text()) if faults.exists() else []:
        if re.search(fault["match"], text) and fault.get("stage") in (None, *stages()):
            if fault["do"] == "hang":
                time.sleep(600)
            fail(f"forced failure of: {text}")
    with daemon() as state:
        match args:
            case ["version", *_]:
                print(json.dumps({"Client": {"Version": "26.1.5"}, "Server": {"ApiVersion": "1.45"}}))
            case ["info", *_]:
                print("Server Version: 26.1.5")
            case ["pull", *rest]:
                pull(state, rest)
            case ["compose", "--ansi", "never", *rest] | ["compose", *rest]:
                compose(state, ["version"] if rest[:1] == ["version"] else rest)
            case ["ps", *rest]:
                ps(state, rest)
            case ["start", *names]:
                for name in names:
                    start(find(state, name))
            case ["stop", *names]:
                for name in names:
                    stop(find(state, name))
            case ["rm", *names]:
                for name in names:
                    container = find(state, name)
                    if alive(container):
                        fail(f"container {name} is running: stop the container before removing")
                    del state["containers"][container["name"]]
            case ["network", "ls", *_]:
                pass
            case ["fake-reboot"]:
                for container in state["containers"].values():
                    halt(container)
                for container in state["containers"].values():
                    if container["restart"] == "unless-stopped" and container["wanted"]:
                        start(container)
            case ["fake-end"]:
                for container in state["containers"].values():
                    halt(container)
            case _:
                sys.exit(f"fake docker: {text} is not implemented")


main(sys.argv[1:])
