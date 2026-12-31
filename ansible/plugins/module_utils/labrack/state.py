"""state.json, and who is running the operation it names.

The state file is the only coordination between runs: no lock files. `pending_operation` names the process that owns
it, so a later run can tell an operation in progress from an interrupted one. A run that writes it holds locked() just
for as long as it takes to see that nobody else has, and to write.
"""
import contextlib
import fcntl
import json
import os
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import Failure

SCHEMA = 1
MARK = "LABRACK_OPERATION"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read(path):
    """The state, or None when there is no file. A file that can't be understood is an error, never "nothing"."""
    try:
        state = json.loads(Path(path).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise Failure(f"{path}: can't be read: {error}") from None
    if not isinstance(state, dict) or state.get("schema_version") != SCHEMA:
        raise Failure(f"{path}: schema_version must be {SCHEMA}")
    return state


@contextlib.contextmanager
def locked(directory):
    """Hold the only lock on a directory while something in it is checked and replaced.

    The lock is on the directory itself, so there is no lock file, and the kernel drops it when its process ends.
    """
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(path, state):
    """Replace the file in one step: a reader, or a crash, finds the old state or the new one.

    The temporary file is this writer's alone. One that a crash left behind goes with the next write.
    """
    path = Path(path)
    for left in path.parent.glob(f".{path.name}.*-*.tmp"):
        if not _started(left.name.split(".")[-2].partition("-")[0]):
            left.unlink(missing_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            json.dump(state, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.rename(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    sync_dir(path.parent)


def _started(pid):
    """When a process started, in clock ticks since the kernel did, or None when there is no such process."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])
    except (OSError, ValueError):
        return None


def owner():
    """This process, in a way no other can match: a PID is reused, and in a container the boot ID is the host's."""
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return {"pid": os.getpid(), "started": _started(os.getpid()), "boot_id": boot}


def is_active(operation):
    who = operation.get("owner") or {}
    if who.get("boot_id") != owner()["boot_id"] or not isinstance(who.get("pid"), int):
        return False
    return who["pid"] != os.getpid() and _started(who["pid"]) == who.get("started")


def kill_orphans(operation_id):
    """End what an interrupted run left running: its children carry the operation's ID in their environment."""
    mark, deadline = f"{MARK}={operation_id}".encode(), time.monotonic() + 15
    while True:
        found = []
        for path in Path("/proc").glob("[0-9]*/environ"):
            try:
                if mark in path.read_bytes().split(b"\0") and _state(path.parent) != "Z":
                    found.append(int(path.parent.name))
            except OSError:
                continue  # it ended, or it is another user's, which ours never are
        if not found:
            return
        if time.monotonic() > deadline:
            raise Failure(f"processes {found} of the interrupted operation don't end")
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.05)


def _state(process):
    return (process / "stat").read_text().rpartition(")")[2].split()[0]
