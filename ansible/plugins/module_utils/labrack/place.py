"""Swap a checked, staged bundle into an instance, so that a crash at any point can be undone or repeated."""
import contextlib
import ctypes
import errno
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

from . import Failure, say, state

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


def copy(source, target):
    """Copy what is in one directory into another, with every attribute."""
    done = subprocess.run(["cp", "-a", "--", f"{source}/.", str(target)], capture_output=True, text=True)
    if done.returncode:
        raise Failure(done.stderr.strip())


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


def _rename_new(source, target):
    """Move in one step without replacing even an empty directory (renameat2, RENAME_NOREPLACE)."""
    libc, here, no_replace = ctypes.CDLL(None, use_errno=True), -100, 1
    if libc.renameat2(here, os.fsencode(source), here, os.fsencode(target), no_replace):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))


def publish(source, target):
    """Give a file or directory a new name, or raise FileExistsError when something has it, however late it came."""
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError:  # a directory, or a filesystem without hard links, such as a network share
        try:
            _rename_new(source, target)
        except OSError as error:
            if error.errno != errno.EINVAL or not os.path.isdir(source) or os.path.islink(source):
                raise
            # NFS has no such flag. Its plain rename puts a directory in the place of nothing but an empty one.
            if os.path.lexists(target):
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target)) from None
            os.rename(source, target)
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


def swap(instance, staging, old, mounts, copy=copy):
    """Put everything that is staged where it belongs: the host directories, by setting, and the instance's files."""
    for name, target in mounts.items():
        fill(Path(staging) / "mounts" / name, target, old, name, copy)
    place(instance, staging, old)
    remove(staging)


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


def _identify(path):
    """An entry's identity. A directory's is its inode alone, as its time changes with what is put in it."""
    found = identity(path)
    return found[:1] if found and os.path.isdir(path) and not os.path.islink(path) else found


def _work(target, old):
    """Where fill() copies to first: inside the target, to be on its filesystem, under a name no other restore has."""
    return Path(target) / f".labrack{Path(old).name}"


def fill(source, target, old, name, copy=copy):
    """Copy a restored external directory to where it belongs, which must be absent or empty.

    That directory isn't the instance's, so something else can write there at any moment. Nothing of that is replaced,
    and what this puts there is recorded in old before it gets its place, so that withdraw() takes back only that.
    """
    source, target, old, work = Path(source), Path(target), Path(old), _work(target, old)

    def check():
        if target.is_symlink() or target.exists() and (not target.is_dir()
                                                       or any(child != work for child in target.iterdir())):
            raise Failure(f"{target} is not an empty directory")
    check()
    target.mkdir(parents=True, exist_ok=True)
    work.mkdir(0o700)
    try:
        copy(source, work)
    except Failure as error:
        raise Failure(f"can't restore {target}: {error}") from None
    work.chmod(0o700)
    check()
    record = {os.path.relpath(os.path.join(top, child), work): _identify(os.path.join(top, child))
              for top, dirs, files in os.walk(work) for child in (*dirs, *files)}
    old.mkdir(0o700, exist_ok=True)
    state.write(old / f"mount-{name}.json", record)
    for child in sorted(work.iterdir()):
        try:
            publish(child, target / child.name)
        except FileExistsError:
            raise Failure(f"{target / child.name} exists already: something else writes to {target}") from None
    work.rmdir()
    shutil.copystat(source, target)
    if os.geteuid() == 0:
        os.chown(target, source.stat().st_uid, source.stat().st_gid)


def withdraw(target, old, name):
    """Take back what fill() put in an external directory, from wherever it stopped. Safe to run again.

    Whatever was put there or changed by something else stays, in the directories it is in. Returns whether any did.
    """
    target, work = Path(target), _work(target, old)
    if target.is_symlink() or not target.is_dir():
        return False
    if os.path.lexists(work):
        remove(work)
    try:
        record = json.loads((Path(old) / f"mount-{name}.json").read_bytes())
    except FileNotFoundError:
        return False  # fill() didn't get as far as putting anything there
    _take_back(target, "", record, f".labrack-withdraw{Path(old).name}")
    return any(target.iterdir())


def _take_back(directory, prefix, record, private):
    with holding(directory / private) as saved:
        names = {child.name for child in directory.iterdir()}
        if saved.exists():  # interrupted after moving an entry out of the way
            names.update(child.name for child in saved.iterdir())
        for name in sorted(names):
            child, key = directory / name, prefix + name
            expected = record.get(key)
            if not expected:
                continue
            if len(expected) == 1 and _identify(child) == expected:
                if os.geteuid() != 0:
                    child.chmod(0o700)
                _take_back(child, f"{key}/", record, private)
                if any(child.iterdir()):  # contains someone else's files
                    continue
            retract(child, expected, saved / name)


@contextlib.contextmanager
def holding(directory):
    """A private directory on the same filesystem. Never sweep it: an interrupted move can leave other files here."""
    if os.path.lexists(directory):
        status = directory.lstat()
        if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid() or status.st_mode & 0o077:
            raise Failure(f"{directory} is not a private directory")
    yield directory
    try:
        directory.rmdir()
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def retract(path, expected, saved):
    """Check the entry that was actually moved. Its private name is stable across retries of the operation."""
    if not os.path.lexists(saved):
        if not expected or _identify(path) != expected:
            return
        if not saved.parent.exists():
            saved.parent.mkdir(0o700)
        try:
            path.rename(saved)
        except FileNotFoundError:
            return
    if expected and _identify(saved) == expected:
        if len(expected) != 1:
            saved.unlink()
            return
        try:
            saved.rmdir()
            return
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
    try:
        _rename_new(saved, path)
    except FileExistsError:
        say(f"warning: {path} was taken again; the displaced entry is preserved at {saved}")
