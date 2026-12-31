#!/usr/bin/env python3
"""Bundles: what the writer saves, and everything the hardened unpacker refuses before live data is touched."""
import hashlib
import io
import json
import os
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path

import harness
from labrack import bundle, place

META = {"app": "mailpit", "instance": "default", "source_origin": "https://example.com", "app_version": "v1.0.0",
        "artifacts": {}, "engine_release": "v0.1.0", "created_at": "2026-01-01T00:00:00+00:00", "mounts": {}}


class Case(harness.unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.bundle, self.staging = self.dir / "b.tar.zst", self.dir / "staging"


class Hostile(Case):
    """Each bundle is well formed and lists its own entries, except for the one thing its test is about."""

    def write(self, *extra, meta=None, entries=None, tail=b"", drop=()):
        defaults = [("data", tarfile.DIRTYPE, b"", {}), ("settings.yml", tarfile.REGTYPE, b"{}", {}),
                    ("secrets.yml", tarfile.REGTYPE, b"{}", {})]
        members = [item for item in defaults if item[0] not in drop] + list(extra)
        listed, out = {}, io.BytesIO()
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for name, kind, content, fields in members:
                info = tarfile.TarInfo(name)
                info.type, info.size, info.mode = kind, len(content), 0o755 if kind == tarfile.DIRTYPE else 0o644
                for key, value in fields.items():
                    setattr(info, key, value)
                tar.addfile(info, io.BytesIO(content))
                listed[name] = {
                    tarfile.DIRTYPE: {"type": "dir"}, tarfile.SYMTYPE: {"type": "symlink", "target": info.linkname},
                    tarfile.LNKTYPE: {"type": "hardlink", "target": info.linkname},
                }.get(kind, {"type": "file", "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})
            body = json.dumps({"bundle_schema": 1, **META, "entries": listed | (entries or {})} | (meta or {})).encode()
            info = tarfile.TarInfo("bundle.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        data = subprocess.run(["zstd", "-qc"], input=out.getvalue() + tail, capture_output=True, check=True).stdout
        self.bundle.write_bytes(data)

    def refuses(self, text, *extra, free=None, **options):
        self.write(*extra, **options)
        with self.assertRaises(bundle.BundleError) as caught:
            bundle.read(self.bundle, self.staging, free)
        self.assertIn(text, str(caught.exception))
        self.assertEqual(sorted(path.name for path in self.dir.iterdir()), ["b.tar.zst"])

    def file(self, name, content=b"x", **fields):
        return name, tarfile.REGTYPE, content, fields

    def link(self, name, target, kind=tarfile.SYMTYPE):
        return name, kind, b"", {"linkname": target}

    def test_a_good_one_passes(self):
        sub = ("data/sub", tarfile.DIRTYPE, b"", {})
        self.write(sub, self.file("data/sub/a"), self.link("data/b", "sub/../sub/a"),
                   self.link("data/c", "data/sub/a", tarfile.LNKTYPE))
        self.assertEqual(bundle.read(self.bundle, self.staging)["app"], "mailpit")
        self.assertEqual(self.staging.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.staging / "data/b").read_text(), "x")

    def test_traversal(self):
        for name in ("../evil", "data/../../evil", "data/.."):
            self.refuses("contains ../", self.file(name))

    def test_absolute(self):
        self.refuses("starts with /", self.file("/etc/cron.d/evil"))
        self.refuses("starts with /", self.file("//data/evil"))

    def test_symlinks_that_escape(self):
        for target in ("", "/etc/passwd", "..", "../settings.yml", "x/../../../etc"):
            self.refuses("outside the bundle", self.link("data/a", target))
        self.refuses("is not a directory", self.link("data", "."), drop=("data",))
        self.refuses("is not a directory", self.link("mounts/library", "."))
        # Each looks harmless alone: together they climb out of data/.
        self.refuses("outside the bundle", ("data/d", tarfile.DIRTYPE, b"", {}), ("data/d/e", tarfile.DIRTYPE, b"", {}),
                     self.link("data/d/e/up", "../.."), self.link("data/z", "d/e/up/.."))
        self.refuses("can't be followed", self.link("data/a", "b"), self.link("data/b", "a"))

    def test_writing_through_a_symlink(self):
        self.refuses("not inside a directory", self.link("data/a", "."), self.file("data/a/evil"))

    def test_hardlinks_that_escape(self):
        for target in ("/etc/passwd", "../../etc/passwd", "settings.yml", "data/missing"):
            self.refuses("hard link", self.link("data/a", target, tarfile.LNKTYPE))

    def test_special_files(self):
        for kind in (tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE):
            self.refuses("special file", ("data/a", kind, b"", {}))
        self.refuses("is not a directory", self.file("data", b"x"), drop=("data",))
        self.refuses("is not a directory", self.file("mounts/library", b"x"))

    def test_setuid_and_setgid(self):
        for mode in (0o4755, 0o2755):
            self.refuses("setuid or setgid", self.file("data/a", mode=mode))

    def test_duplicates(self):
        self.refuses("twice", self.file("data/a"), self.file("data/a", b"y"))
        self.refuses("twice", self.file("settings.yml", b"x"))
        self.refuses("not a plain path", self.file("data/a"), self.file("data/./a"))

    def test_more_than_the_free_space(self):
        self.refuses("bytes free", self.file("data/a", b"x" * 100_000), free=100_000)
        self.refuses("bytes free", *(self.file(f"data/{i}", b"") for i in range(100)), free=200_000)
        self.write()  # a header that claims far more than the disk has is refused before any of it is read
        with tempfile.TemporaryFile() as out:
            info = tarfile.TarInfo("data")
            info.type = tarfile.DIRTYPE
            huge = tarfile.TarInfo("data/a")
            huge.size = 1 << 60
            out.write(info.tobuf() + huge.tobuf(tarfile.GNU_FORMAT) + b"x" * 1024)
            out.seek(0)
            self.bundle.write_bytes(subprocess.run(["zstd", "-qc"], stdin=out, capture_output=True, check=True).stdout)
        with self.assertRaisesRegex(bundle.BundleError, "bytes free"):
            bundle.read(self.bundle, self.staging)

    def test_a_header_that_would_fill_memory(self):
        self.refuses("too large", self.file("data/a", pax_headers={"comment": "x" * (2 << 20)}))

    def test_compose_files_and_units(self):
        for name in ("docker-compose.yml", "compose.yaml", "mailpit.service", "config/ui-auth", "state.json", "mounts"):
            self.refuses("does not belong in a bundle", self.file(name))

    def test_contents_that_do_not_match_bundle_json(self):
        self.refuses("does not match", self.file("data/a"), entries={
            "data/a": {"type": "file", "size": 1, "sha256": "0" * 64}})
        self.refuses("does not match", entries={"data/missing": {"type": "dir"}})
        self.refuses("bundle_schema", meta={"bundle_schema": 2})
        self.refuses("bundle_schema", ("data/closed", tarfile.DIRTYPE, b"", {"mode": 0o500}),
                     self.file("data/closed/a"), meta={"bundle_schema": 2})
        self.refuses("mounts in the archive", meta={"mounts": {"library": "/srv/notes"}})
        self.refuses("lacks a field", meta={"app": None})
        self.refuses("has no secrets.yml", drop=("secrets.yml",))
        self.refuses("after the end", tail=b"x" * 20480)

    def test_damage(self):
        self.write(self.file("data/a", os.urandom(300_000)))
        whole = self.bundle.read_bytes()
        flipped = bytearray(whole)
        flipped[len(whole) // 2] ^= 1
        for data in (whole[:len(whole) // 2], whole[:-4], bytes(flipped), b"", b"not a bundle"):
            self.bundle.write_bytes(data)
            with self.assertRaises(bundle.BundleError):
                bundle.read(self.bundle, self.staging)
            self.assertFalse(self.staging.exists())


class Writer(Case):
    def setUp(self):
        super().setUp()
        self.instance = self.dir / "instance"
        (self.instance / "data/mail").mkdir(parents=True)
        for name in ("settings.yml", "secrets.yml"):
            (self.instance / name).write_text("{}")
            (self.instance / name).chmod(0o600)

    def create(self, **options):
        return bundle.create(self.bundle, self.instance, META, **options)

    def test_round_trip(self):
        mail = self.instance / "data/mail"
        odd = [os.fsencode(mail) + b"/" + name for name in (b"a b$'\"\n", b"\xff\xfe", "é".encode(), b"n" * 200)]
        for path in odd:
            Path(os.fsdecode(path)).write_bytes(path)
        (mail / "link").symlink_to("a b$'\"\n")
        (mail / "hard").hardlink_to(os.fsdecode(odd[2]))
        (mail / "closed").mkdir()
        (mail / "closed/file").write_text("x")
        (mail / "closed").chmod(0o500)
        self.addCleanup(lambda: [path.chmod(0o700) for path in self.dir.rglob("closed")])
        os.utime(mail, (5, 5))
        made = self.create()
        self.assertEqual((made["warnings"], self.bundle.stat().st_mode & 0o777), ([], 0o600))
        self.assertEqual(made["sha256"], bundle.digest(self.bundle))
        meta = bundle.read(self.bundle, self.staging)
        self.assertEqual(meta["entries"]["data/mail/closed/file"]["sha256"], hashlib.sha256(b"x").hexdigest())
        for path in odd:
            self.assertEqual(Path(os.fsdecode(path.replace(b"/instance/", b"/staging/"))).read_bytes(), path)
        self.assertEqual((self.staging / "data/mail/link").readlink(), Path("a b$'\"\n"))
        self.assertEqual((self.staging / "data/mail/closed").stat().st_mode & 0o777, 0o500)
        self.assertEqual((self.staging / "data/mail").stat().st_mtime, 5)
        self.assertEqual((self.staging / "secrets.yml").stat().st_mode & 0o777, 0o600)

    def test_what_it_cannot_keep_is_a_warning(self):
        mail = self.instance / "data/mail"
        os.mkfifo(mail / "pipe")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(mail / "socket"))
        (mail / "tool").write_text("x")
        (mail / "tool").chmod(0o4755)
        made = self.create()
        self.assertEqual(len(made["warnings"]), 3, made["warnings"])
        self.assertNotIn("data/mail/pipe", bundle.read(self.bundle)["entries"])

    def test_data_that_could_not_be_restored_fails_the_backup(self):
        (self.instance / "data/mail/link").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(bundle.BundleError, "outside the bundle"):
            self.create()

    def test_unreadable_data_fails_the_backup(self):
        if os.geteuid() == 0:
            self.skipTest("root can read everything")
        (self.instance / "data/mail/secret").write_text("x")
        (self.instance / "data/mail/secret").chmod(0)
        with self.assertRaisesRegex(bundle.BundleError, "Permission denied"):
            self.create()

    def test_a_snapshot_replaces_a_live_database(self):
        for name in ("mailpit.db", "mailpit.db-wal", "mailpit.db-shm"):
            (self.instance / "data/mail" / name).write_text("live")
        (self.dir / "snapshot").write_text("snapshot")
        self.create(replace={"data/mail/mailpit.db": str(self.dir / "snapshot")})
        bundle.read(self.bundle, self.staging)
        self.assertEqual([path.name for path in (self.staging / "data/mail").iterdir()], ["mailpit.db"])
        self.assertEqual((self.staging / "data/mail/mailpit.db").read_text(), "snapshot")


class Place(Case):
    def test_undo_from_every_step(self):
        """Stop place() before each rename in turn. undo() gives back the same instance, however often it runs."""
        def tree(top):
            return {str(path.relative_to(top)): path.read_text() for path in top.rglob("*") if path.is_file()}

        real = Path.rename
        for settings_exist in (True, False):
            for stop_at in range(7):
                with tempfile.TemporaryDirectory(dir=self.dir) as work:
                    live, staged, old = Path(work) / "live", Path(work) / "staged", Path(work) / "old"
                    for top, text in ((live, "old"), (staged, "new")):
                        (top / "data").mkdir(parents=True)
                        (top / "data/file").write_text(text)
                        (top / "settings.yml").write_text(text)
                        (top / "secrets.yml").write_text(text)
                    if not settings_exist:
                        (live / "settings.yml").unlink()
                    before, count = tree(live), 0

                    def rename(path, target, stop_at=stop_at):
                        nonlocal count
                        count += 1
                        if count > stop_at:
                            raise KeyboardInterrupt
                        return real(path, target)

                    with harness.unittest.mock.patch.object(Path, "rename", rename):
                        try:
                            place.place(live, staged, old)
                            self.assertEqual(set(tree(live).values()), {"new"})
                        except KeyboardInterrupt:
                            pass
                    for _ in range(2):
                        place.undo(live, old)
                        self.assertEqual(tree(live), before, (settings_exist, stop_at))


if __name__ == "__main__":
    harness.main()
