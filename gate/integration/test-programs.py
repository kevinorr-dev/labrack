"""The programs that bundles and host directories go through: zstd and cp."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from labrack import Failure, bundle, place

META = {"app": "mailpit", "instance": "default", "source_origin": "https://example.com", "app_version": "v1.0.0",
        "artifacts": {}, "engine_release": "v0.1.0", "created_at": "2026-01-01T00:00:00+00:00", "mounts": {}}


class Programs(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_a_bundle_there_and_back_and_what_damage_does(self):
        path, staging, instance = self.dir / "b.tar.zst", self.dir / "staging", self.dir / "instance"
        (instance / "data").mkdir(parents=True)
        content = os.urandom(300_000)
        (instance / "data/a").write_bytes(content)
        for name in ("settings.yml", "secrets.yml"):
            (instance / name).write_text("{}")
        made = bundle.create(path, instance, META, bundle.Zstd())
        self.assertEqual(made["sha256"], bundle.digest(path))
        whole = path.read_bytes()
        self.assertEqual(whole[:4], b"\x28\xb5\x2f\xfd")  # zstd's magic number
        bundle.read(path, bundle.Zstd(), staging)
        self.assertEqual((staging / "data/a").read_bytes(), content)
        place.remove(staging)
        flipped = bytearray(whole)
        flipped[len(whole) // 2] ^= 1
        for data in (whole[:len(whole) // 2], whole[:-4], bytes(flipped), b"", b"not a bundle"):
            path.write_bytes(data)
            with self.assertRaises(bundle.BundleError):
                bundle.read(path, bundle.Zstd(), staging)
            self.assertFalse(staging.exists())

    def test_a_zstd_that_fails_fails_the_bundle(self):
        program = self.dir / "zstd"
        program.write_text("#!/bin/sh\necho 'no space left' >&2\nexit 1\n")
        program.chmod(0o755)
        path = f"{self.dir}:{os.environ['PATH']}"
        with patch.dict(os.environ, {"PATH": path}), open(self.dir / "out", "wb") as out, \
                self.assertRaisesRegex(bundle.BundleError, "no space left"), bundle.Zstd().writer(out.fileno()) as file:
            file.write(b"x" * (1 << 20))

    def test_cp_keeps_every_attribute(self):
        source, target = self.dir / "source", self.dir / "target"
        (source / "sub").mkdir(parents=True)
        (source / "odd \udcff\n name").write_text("x")
        os.utime(source / "odd \udcff\n name", (1, 1))
        (source / "sub/same").hardlink_to(source / "odd \udcff\n name")
        (source / "dangling").symlink_to("nowhere")
        (source / "sub").chmod(0o750)
        target.mkdir()
        place.fill(source, target, self.dir / ".old", "library")
        self.assertEqual((target / "odd \udcff\n name").stat().st_mtime, 1)
        self.assertTrue((target / "sub/same").samefile(target / "odd \udcff\n name"))
        self.assertEqual((target / "dangling").readlink(), Path("nowhere"))
        self.assertEqual((target / "sub").stat().st_mode & 0o777, 0o750)
        with self.assertRaisesRegex(Failure, "cp: "):
            place.copy(self.dir / "missing", target)
