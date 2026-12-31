"""Swap a checked, staged bundle into an instance, so that a crash at any point can be undone or repeated."""
import contextlib
import ctypes
import os
import shutil
import subprocess
from pathlib import Path

from . import Failure

NAMES = ("data", "settings.yml", "secrets.yml")


def remove(path):
    path = Path(path)
    if path.is_dir() and not path.is_symlink():
        if os.geteuid() != 0:
            with contextlib.suppress(OSError):
                os.chmod(path, 0o700)
                for top, dirs, _ in os.walk(path):
                    for name in dirs:
                        child = os.path.join(top, name)
                        if not os.path.islink(child):
                            os.chmod(child, 0o700)
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def identity(path):
    """What tells a file from every other one, a copy too, and stays the same when publish() gives it a new name.

    None when there is no such file. The device is not part of it, as its number can change when the guest restarts. The
    time is, because a new file can get the inode number of one that was deleted.
    """
    try:
        status = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [status.st_ino, status.st_mtime_ns]


def publish(source, target):
    """Rename a file, or raise FileExistsError when something has the new name, however late it came."""
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:  # a filesystem without hard links, such as a network share
        libc, here, no_replace = ctypes.CDLL(None, use_errno=True), -100, 1
        if libc.renameat2(here, os.fsencode(source), here, os.fsencode(target), no_replace):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target)) from None
    else:
        os.unlink(source)


def place(instance, staging, old):
    """Move the staged files in, keeping what they replace in old, with a marker for what wasn't there.

    When it is repeated, old keeps what was there before the first time.
    """
    instance, staging, old = Path(instance), Path(staging), Path(old)
    os.sync()  # the staged files are on disk before anything points to them
    old.mkdir(0o700, exist_ok=True)
    for name in NAMES:
        if os.path.lexists(old / name) or (old / f"{name}.absent").exists():
            remove(instance / name)
        elif os.path.lexists(instance / name):
            (instance / name).rename(old / name)
        else:
            (old / f"{name}.absent").touch()
        (staging / name).rename(instance / name)
    os.sync()


def undo(instance, old):
    """Put back what place() moved to old, from wherever it stopped. Safe to run again."""
    instance, old = Path(instance), Path(old)
    for name in NAMES:
        if os.path.lexists(old / name):
            remove(instance / name)
            (old / name).rename(instance / name)
        elif (old / f"{name}.absent").exists():
            remove(instance / name)
    os.sync()


def fill(source, target):
    """Copy a restored external directory to where it belongs, which must be absent or empty."""
    target = Path(target)
    if target.is_symlink() or target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise Failure(f"{target} is not an empty directory")
    target.mkdir(parents=True, exist_ok=True)
    done = subprocess.run(["cp", "-a", "--", f"{source}/.", str(target)], capture_output=True, text=True)
    if done.returncode:
        raise Failure(f"can't restore {target}: {done.stderr.strip()}")
