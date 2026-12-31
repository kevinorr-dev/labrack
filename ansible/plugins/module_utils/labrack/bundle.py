"""Backup bundles: writing one, and reading one without trusting it.

A bundle is a zstd-compressed tar of `data/`, `settings.yml`, `secrets.yml`, optionally `mounts/<setting>/`, and
`bundle.json` last, which lists every other entry with its SHA-256. The reader accepts exactly what the writer
produces. In particular nothing else at the top level: a Compose file or systemd unit in a bundle is refused, and
the engine renders its own.
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile

from . import Failure, place

SCHEMA = 1
FILES = ("settings.yml", "secrets.yml")
META = "bundle.json"
META_LIMIT = 64 << 20
HEADER_LIMIT = 1 << 20
ENTRY_COST = 4096  # what an entry takes on disk besides its content, so that a flood of empty files counts too
STRINGS = ("app", "instance", "source_origin", "engine_release", "created_at")


class BundleError(Failure):
    pass


class Zstd:
    """The zstd program, as a file to write to or read from."""

    def is_installed(self):
        return bool(shutil.which("zstd"))

    @contextlib.contextmanager
    def writer(self, out):
        """A file whose content is compressed into the file descriptor `out`."""
        with tempfile.TemporaryFile() as errors:
            zstd = subprocess.Popen(["zstd", "-q", "-c", "-T0"], stdin=subprocess.PIPE, stdout=out, stderr=errors)
            try:
                with zstd.stdin:
                    yield zstd.stdin
            except BrokenPipeError:
                pass  # zstd ended early, and says why
            except BaseException:
                zstd.kill()
                raise
            finally:
                code = zstd.wait()
            self._check(code, errors)

    @contextlib.contextmanager
    def reader(self, source):
        """A file with the decompressed content of the open file `source`."""
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
                ["zstd", "-d", "-c", "-q"], stdin=source, stdout=subprocess.PIPE, stderr=errors) as zstd:
            try:
                yield zstd.stdout
            except BaseException:
                zstd.kill()
                raise
            self._check(zstd.wait(), errors)

    def _check(self, code, errors):
        if code:
            errors.seek(0)
            raise BundleError(f"zstd: {errors.read(500).decode(errors='replace').strip()}")


def digest(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def tree_size(path):
    """Bytes the files under path hold. Raises OSError when a directory can't be read."""
    def stop(error):
        raise error
    total = 0
    for top, _, files in os.walk(path, onerror=stop):
        total += ENTRY_COST + sum(os.lstat(os.path.join(top, name)).st_size + ENTRY_COST for name in files)
    return total


class _Hashing:
    def __init__(self, file):
        self.file, self.sha256 = file, hashlib.sha256()

    def read(self, size=-1):
        chunk = self.file.read(size)
        self.sha256.update(chunk)
        return chunk


class _Writer:
    def __init__(self, tar):
        self.tar, self.entries, self.warnings = tar, {}, []

    def _info(self, name, status, kind):
        info = tarfile.TarInfo(name)
        info.type, info.mode = kind, status.st_mode & 0o1777
        info.uid, info.gid, info.mtime = status.st_uid, status.st_gid, int(status.st_mtime)
        if status.st_mode & 0o6000:
            self.warnings.append(f"{name}: saved without its setuid or setgid bit")
        return info

    def file(self, name, path):
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
            info = self._info(name, os.fstat(file.fileno()), tarfile.REGTYPE)
            info.size = os.fstat(file.fileno()).st_size
            reader = _Hashing(file)
            self.tar.addfile(info, reader)
        self.entries[name] = {"type": "file", "size": info.size, "sha256": reader.sha256.hexdigest()}

    def tree(self, name, path, replace=None):
        """Add a directory. `replace` gives other content for some files, and leaves out a database's side files."""
        replace = replace or {}
        skip = {extra + suffix for extra in replace for suffix in ("-wal", "-shm", "-journal")}
        self.tar.addfile(self._info(name, os.lstat(path), tarfile.DIRTYPE))
        self.entries[name] = {"type": "dir"}
        for child in sorted(os.listdir(path)):
            entry, source = f"{name}/{child}", os.path.join(path, child)
            if entry in skip:
                continue
            status = os.lstat(source)
            if stat.S_ISDIR(status.st_mode):
                self.tree(entry, source, replace)
            elif stat.S_ISREG(status.st_mode):
                self.file(entry, replace.get(entry, source))
            elif stat.S_ISLNK(status.st_mode):
                info = self._info(entry, status, tarfile.SYMTYPE)
                info.linkname = os.readlink(source)
                self.tar.addfile(info)
                self.entries[entry] = {"type": "symlink", "target": info.linkname}
            else:
                self.warnings.append(f"{entry}: not saved, it is a socket, pipe or device")


def create(path, instance, meta, zstd, replace=None, mounts=None):
    """Write a 0600 bundle at path, which must not exist, then read it back. Returns its SHA-256 and warnings."""
    out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(out, 0o600)
        with zstd.writer(out) as file, tarfile.open(fileobj=file, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            writer = _Writer(tar)
            writer.tree("data", os.path.join(instance, "data"), replace)
            for name in FILES:
                writer.file(name, os.path.join(instance, name))
            for name, source in (mounts or {}).items():
                writer.tree(f"mounts/{name}", source)
            body = json.dumps({"bundle_schema": SCHEMA, **meta, "entries": writer.entries}, indent=1).encode()
            if len(body) > META_LIMIT:
                raise BundleError(f"{instance}: too many files for one bundle")
            info = tarfile.TarInfo(META)
            info.size, info.mode = len(body), 0o600
            tar.addfile(info, io.BytesIO(body))
        os.fsync(out)
    except (OSError, BundleError) as error:
        raise BundleError(f"{path}: can't write the bundle: {error}") from None
    finally:
        os.close(out)
    sha256 = digest(path)
    if read(path, zstd)["entries"] != writer.entries or digest(path) != sha256:
        raise BundleError(f"{path}: the bundle reads back differently")
    return {"sha256": sha256, "size": os.path.getsize(path), "warnings": writer.warnings}


class _Member(tarfile.TarInfo):
    """Refuses an extended header that would fill memory before the entry it describes can be checked."""

    def _proc_member(self, tar):
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) and self.size > HEADER_LIMIT:
            raise BundleError(f"a {self.type!r} header of {self.size} bytes is too large")
        return super()._proc_member(tar)


def _root(name):
    """The tree an entry belongs to and may link within: `data`, or `mounts/<setting>`."""
    parts = name.split("/")
    return "/".join(parts[:2]) if parts[0] == "mounts" else parts[0]


def _check_name(name, entries):
    parts = name.split("/")
    if "\0" in name:
        raise BundleError(f"{name!r} contains a null byte")
    if name.startswith("/"):
        raise BundleError(f"{name!r} starts with /")
    if ".." in parts:
        raise BundleError(f"{name!r} contains ../")
    if "" in parts or "." in parts:
        raise BundleError(f"{name!r} is not a plain path")
    if name in entries:
        raise BundleError(f"{name!r} is in the bundle twice")
    if name not in (*FILES, META) and parts[0] != "data" and not (parts[0] == "mounts" and len(parts) > 1):
        raise BundleError(f"{name!r} does not belong in a bundle")
    parent = name.rpartition("/")[0]
    if name != _root(name) and entries.get(parent, {}).get("type") != "dir":
        raise BundleError(f"{name!r} is not inside a directory of the bundle")


def _check_link(name, target, entries):
    """Follow a symlink through the bundle's own entries, and refuse it if any step leaves its tree."""
    if not target or "\0" in target or target.startswith("/"):
        raise BundleError(f"{name!r} links to {target!r}, outside the bundle")
    root = _root(name).split("/")
    at, left, hops = name.split("/")[:-1], target.split("/"), 0
    while left:
        part = left.pop(0)
        if part in ("", "."):
            continue
        at = at[:-1] if part == ".." else at + [part]
        if at[:len(root)] != root:
            raise BundleError(f"{name!r} links to {target!r}, outside the bundle")
        entry = entries.get("/".join(at), {})
        if entry.get("type") == "symlink":
            hops += 1
            if hops > 40 or not entry["target"] or entry["target"].startswith("/"):
                raise BundleError(f"{name!r} links to {target!r}, which can't be followed inside the bundle")
            at, left = at[:-1], entry["target"].split("/") + left
    if at[:len(root)] != root:
        raise BundleError(f"{name!r} links to {target!r}, outside the bundle")


def _no_duplicates(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key is given twice")
    return found


def _check_meta(body, entries):
    if body is None:
        raise BundleError(f"the bundle has no {META}")
    try:
        meta = json.loads(body, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as error:
        raise BundleError(f"{META} is not valid JSON: {error}") from None
    if not isinstance(meta, dict) or meta.get("bundle_schema") != SCHEMA:
        found = meta.get("bundle_schema") if isinstance(meta, dict) else None
        raise BundleError(f"{META} has bundle_schema {found!r}; this engine reads {SCHEMA}")
    if any(not isinstance(meta.get(key), str) for key in STRINGS) or not isinstance(meta.get("artifacts"), dict) \
            or not isinstance(meta.get("app_version"), str | None) or not isinstance(meta.get("mounts"), dict) \
            or any(not isinstance(k, str) or not isinstance(v, str) for k, v in meta["mounts"].items()):
        raise BundleError(f"{META} lacks a field, or has one of the wrong type")
    listed = meta.get("entries")
    if listed != entries:
        listed = listed if isinstance(listed, dict) else {}
        name = min(name for name in listed.keys() | entries.keys() if listed.get(name) != entries.get(name))
        raise BundleError(f"{name!r} does not match its entry in {META}")
    for name in ("data", *FILES):
        if name not in entries:
            raise BundleError(f"the bundle has no {name}")
    if {name.split("/")[1] for name in entries if name.startswith("mounts/")} != set(meta["mounts"]):
        raise BundleError(f"mounts in the archive do not match {META}")
    return meta


def read(path, zstd, dest=None, free=None):
    """Check a whole bundle and return its bundle.json.

    With dest, a directory that must not exist, its files are written there as they are checked. Nothing is ever
    written through a link, and a refusal removes dest again.
    """
    if dest is None:
        return _read(path, zstd, None, float("inf"))
    os.mkdir(dest, 0o700)
    try:
        if free is None:
            free = shutil.disk_usage(dest).free
        return _read(path, zstd, dest, free)
    except BaseException:
        if os.path.lexists(dest):
            place.remove(dest)
        raise


def _read(path, zstd, dest, free):
    entries, later, body, total = {}, [], None, 0
    try:
        with open(path, "rb") as source, zstd.reader(source) as stream:
            with tarfile.open(fileobj=stream, mode="r|", tarinfo=_Member) as tar:
                for member in tar:
                    name = member.name
                    _check_name(name, entries)
                    if member.mode & 0o6000:
                        raise BundleError(f"{name!r} is setuid or setgid")
                    if not (member.isdir() or member.issym() or member.islnk()
                            or member.isreg() and not member.issparse()):
                        raise BundleError(f"{name!r} is a device, pipe or other special file")
                    if name in (*FILES, META) and not member.isreg():
                        raise BundleError(f"{name!r} is not a regular file")
                    if name == _root(name) and name not in (*FILES, META) and not member.isdir():
                        raise BundleError(f"{name!r} is not a directory")
                    total += ENTRY_COST + (member.size if member.isreg() else 0)
                    if total > free:
                        raise BundleError(f"the bundle needs more than the {free} bytes free on this disk")
                    if name == META:
                        if member.size > META_LIMIT:
                            raise BundleError(f"{META} is too large")
                        body = tar.extractfile(member).read()
                        entries[name] = {}
                        continue
                    entries[name] = _entry(tar, member, entries, dest, later)
            while rest := stream.read(1 << 20):
                if rest.strip(b"\0"):
                    raise BundleError("there is data after the end of the archive")
        entries.pop(META, None)
        for name, entry in entries.items():
            if entry["type"] == "symlink":
                _check_link(name, entry["target"], entries)
        meta = _check_meta(body, entries)
        for target, member in reversed(later):  # directories last, so that a read-only one can still be filled
            _own(target, member)
            os.utime(target, (member.mtime, member.mtime))
        return meta
    except BundleError as error:
        raise BundleError(f"{path}: refused: {error}") from None
    except (tarfile.TarError, EOFError, OSError, ValueError, OverflowError) as error:
        raise BundleError(f"{path}: can't read the bundle: {error}") from None


def unpack(path, dest, app, sha256, zstd):
    """Unpack a backup of an app into the staging directory dest, again if it is there. Returns its bundle.json.

    sha256 is what was recorded when the bundle was written, or nothing when it could be anyone's.
    """
    if sha256 and digest(path) != sha256:
        raise BundleError(f"{path}: SHA-256 is not the one recorded when it was written")
    if os.path.lexists(dest):
        place.remove(dest)
    meta = read(path, zstd, dest)
    if meta["app"] != app:
        place.remove(dest)
        raise BundleError(f"{path}: is a backup of {meta['app']}, not {app}")
    return meta


def _own(target, member):
    if os.geteuid() == 0:
        os.chown(target, member.uid, member.gid)
    os.chmod(target, member.mode & 0o1777)


def _entry(tar, member, entries, dest, later):
    """Write one checked entry below dest, if there is one, and describe it as bundle.json does."""
    name = member.name
    target = os.path.join(dest, name) if dest else None
    if member.isdir():
        if target:
            os.makedirs(target, 0o700)
            later.append((target, member))
        return {"type": "dir"}
    if member.issym():
        if not member.linkname or "\0" in member.linkname or member.linkname.startswith("/"):
            raise BundleError(f"{name!r} links to {member.linkname!r}, outside the bundle")
        if target:
            os.symlink(member.linkname, target)
            if os.geteuid() == 0:
                os.lchown(target, member.uid, member.gid)
        return {"type": "symlink", "target": member.linkname}
    if member.islnk():
        if entries.get(member.linkname, {}).get("type") != "file" or _root(member.linkname) != _root(name):
            raise BundleError(f"{name!r} is a hard link to {member.linkname!r}, outside the bundle")
        if target:
            os.link(os.path.join(dest, member.linkname), target, follow_symlinks=False)
        return {"type": "hardlink", "target": member.linkname}
    sha256, source = hashlib.sha256(), tar.extractfile(member)
    out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600) if target else None
    try:
        if out is not None and name in FILES:
            os.fchmod(out, 0o600)
        size = 0
        while chunk := source.read(1 << 20):
            sha256.update(chunk)
            size += len(chunk)
            if out is not None:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(out, view):]
        if size != member.size:
            raise BundleError(f"{name!r} is cut short")
    finally:
        if out is not None:
            os.close(out)
    if target and name not in FILES:  # settings and secrets stay 0600 and the engine's own
        _own(target, member)
        os.utime(target, (member.mtime, member.mtime))
    return {"type": "file", "size": member.size, "sha256": sha256.hexdigest()}
