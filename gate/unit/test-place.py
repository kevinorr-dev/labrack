"""Swapping in what a restore brings: an instance's own files, and a host directory where others may write too."""
import contextlib
import errno
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from fake import files
from labrack import Failure, place, state
from unit.guest import Killed

patch = unittest.mock.patch.object


class HostDirectory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source, self.number = self.root / "staged", 0
        (self.source / "sub/deep").mkdir(parents=True)
        (self.source / "empty").mkdir()
        for name in ("note", "other", "sub/one", "sub/deep/two"):
            (self.source / name).write_text(name)
        (self.source / "link").symlink_to("sub/one")
        (self.source / "dangling").symlink_to("nowhere")
        (self.source / "odd \udcff\n name").write_text("odd")
        (self.source / "sub").chmod(0o750)
        for name in ("note", "other"):
            os.utime(self.source / name, (1, 1))
        self.source.chmod(0o751)

    def fresh(self):
        """Another target, and the directory where a restore keeps what it needs to undo itself."""
        self.number += 1
        self.target, self.old = self.root / f"target {self.number}", self.root / f".old-{self.number:016x}"
        return self.source, self.target, self.old, "library", files.copy

    def withdraw(self):
        return place.withdraw(self.target, self.old, "library")

    def tree(self, top):
        found = {}
        for path in top.rglob("*"):
            status = path.lstat()
            content = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
            found[str(path.relative_to(top))] = (status.st_mode, content, path.is_dir() or status.st_mtime_ns)
        return found

    def test_the_whole_directory_and_back(self):
        for exists in (False, True):
            with self.subTest(exists=exists):
                arguments = self.fresh()
                if exists:
                    self.target.mkdir()
                place.fill(*arguments)
                self.assertEqual(self.tree(self.target), self.tree(self.source))
                self.assertEqual(self.target.stat().st_mode & 0o777, 0o751)
                self.assertEqual(self.target.stat().st_mtime_ns, self.source.stat().st_mtime_ns)
                for _ in range(2):
                    self.assertFalse(self.withdraw())
                    self.assertEqual(list(self.target.iterdir()), [])

    def test_a_target_that_is_not_empty_is_left_alone(self):
        for kind in ("file in it", "file", "link"):
            with self.subTest(kind):
                arguments = self.fresh()
                if kind == "file in it":
                    self.target.mkdir()
                    (self.target / "note").write_text("theirs")
                elif kind == "file":
                    self.target.write_text("theirs")
                else:
                    (self.root / "theirs").mkdir(exist_ok=True)
                    self.target.symlink_to(self.root / "theirs")
                before = self.tree(self.root)
                with self.assertRaisesRegex(Failure, "is not an empty directory"):
                    place.fill(*arguments)
                self.assertFalse(self.withdraw())
                self.assertEqual(self.tree(self.root), before)

    def test_something_else_writes_there_at_every_step(self):
        """Before each entry gets its place, a file appears: under a name of its own, or under that very name."""
        publish = place.publish
        names = sorted(path.name for path in self.source.iterdir())
        for number, name in enumerate(names):
            for theirs in ("theirs", name):
                for links in (True, False):
                    with self.subTest(name, theirs=theirs, links=links):
                        arguments, moved = self.fresh(), []

                        def crowded(source, target, number=number, theirs=theirs, moved=moved):
                            if len(moved) == number:
                                (self.target / theirs).write_text("theirs")
                            moved.append(target)
                            publish(source, target)
                        no_links = patch(os, "link", side_effect=PermissionError(errno.EPERM, "forced"))
                        with patch(place, "publish", crowded), \
                                no_links if not links else unittest.mock.MagicMock():
                            if theirs == name:
                                with self.assertRaisesRegex(Failure, "exists already: something else writes to"):
                                    place.fill(*arguments)
                            else:
                                place.fill(*arguments)
                        for _ in range(2):
                            self.assertTrue(self.withdraw())
                            self.assertEqual([path.name for path in self.target.iterdir()], [theirs])
                            self.assertEqual((self.target / theirs).read_text(), "theirs")

    def test_something_else_writes_there_while_it_is_copied(self):
        def slow(source, target):
            (self.target / "theirs").write_text("theirs")
            files.copy(source, target)
        with self.assertRaisesRegex(Failure, "is not an empty directory"):
            place.fill(*self.fresh()[:-1], slow)
        self.withdraw()
        self.assertEqual([path.name for path in self.target.iterdir()], ["theirs"])

    def test_what_was_changed_since_stays(self):
        place.fill(*self.fresh())
        (self.target / "sub/deep/theirs").write_text("new")
        (self.target / "note.new").write_text("note")
        os.utime(self.target / "note.new", ns=(0, (self.target / "note").stat().st_mtime_ns))
        os.replace(self.target / "note.new", self.target / "note")  # the same content and time, and another file
        with open(self.target / "other", "a") as file:
            file.write(", and more")
        (self.target / "empty").rmdir()
        (self.target / "empty").symlink_to(self.source)
        for _ in range(2):
            self.assertTrue(self.withdraw())
            self.assertEqual(sorted(self.tree(self.target)), ["empty", "note", "other", "sub", "sub/deep",
                                                              "sub/deep/theirs"])
        self.assertEqual((self.target / "other").read_text(), "other, and more")
        self.assertEqual((self.source / "note").read_text(), "note")

    def test_replaced_between_identification_and_removal(self):
        identify, rename = place._identify, os.rename

        def replace(path):
            result = identify(path)
            if path == victim and replacement.exists():
                replacement.replace(path)
            return result

        def interrupt(source, destination, **options):
            rename(source, destination, **options)
            if Path(source) == victim:
                raise Killed

        for cut, crowded in ((False, False), (True, False), (True, True)):
            with self.subTest(cut=cut, crowded=crowded):
                place.fill(*self.fresh())
                victim, replacement = self.target / "sub/one", self.root / "replacement"
                replacement.write_text("theirs")
                with patch(place, "_identify", replace):
                    if cut:
                        with patch(os, "rename", interrupt), self.assertRaises(Killed):
                            self.withdraw()
                        if crowded:
                            victim.write_text("newer")
                    else:
                        self.assertTrue(self.withdraw())
                for _ in range(2):
                    self.assertTrue(self.withdraw())
                    self.assertEqual(victim.read_text(), "newer" if crowded else "theirs")
                    remaining = [p.read_text() for p in self.target.rglob("*") if p.is_file()]
                    self.assertCountEqual(remaining, ["newer", "theirs"] if crowded else ["theirs"])

    def test_cut_off_at_every_step(self):
        """The part that is there goes, and with it nothing that something else puts there before it is undone."""
        steps = [(files, "copy"), (state, "write"), (place, "publish"), (os, "unlink"), (shutil, "copystat")]
        for module, name in steps:
            real, after = getattr(module, name), 0
            while True:
                arguments, calls = self.fresh(), []

                def cut(*args, real=real, after=after, calls=calls, **options):
                    calls.append(args)
                    if len(calls) == after // 2 + 1:
                        if after % 2:
                            with contextlib.suppress(FileNotFoundError):
                                real(*args, **options)
                        raise Killed
                    return real(*args, **options)
                with self.subTest(name, after=after):
                    try:
                        with patch(module, name, cut):
                            place.fill(*arguments[:-1], files.copy)
                    except Killed:
                        pass
                    else:
                        break
                    (self.target / "theirs").write_text("theirs")
                    self.withdraw()
                    self.assertEqual([path.name for path in self.target.iterdir()], ["theirs"])
                after += 1
            self.assertGreaterEqual(after, 2, name)

    def test_a_directory_moves_where_no_rename_can_be_exclusive(self):
        """As on NFS, whose rename takes no flags. What is there already still stays."""
        libc = unittest.mock.Mock()
        libc.renameat2.return_value = -1
        for taken in (False, True):
            with self.subTest(taken=taken), patch(place.ctypes, "CDLL", return_value=libc), \
                    patch(place.ctypes, "get_errno", return_value=errno.EINVAL):
                target = self.root / f"moved-{taken}"
                if taken:
                    target.mkdir()
                    self.assertRaises(FileExistsError, place.publish, self.source / "empty", target)
                    self.assertTrue((self.source / "empty").exists())
                else:
                    place.publish(self.source / "sub", target)
                    self.assertEqual((target / "one").read_text(), "sub/one")
                    target.rename(self.source / "sub")


class Instance(unittest.TestCase):
    def test_undo_from_every_step(self):
        """Stop place() before each rename in turn. undo() gives back the same instance, however often it runs."""
        def tree(top):
            return {str(path.relative_to(top)): path.read_text() for path in top.rglob("*") if path.is_file()}

        real = Path.rename
        for settings_exist in (True, False):
            for stop_at in range(7):
                with tempfile.TemporaryDirectory() as work:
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

                    with patch(Path, "rename", rename):
                        try:
                            place.place(live, staged, old)
                            self.assertEqual(set(tree(live).values()), {"new"})
                        except KeyboardInterrupt:
                            pass
                    for _ in range(2):
                        place.undo(live, old)
                        self.assertEqual(tree(live), before, (settings_exist, stop_at))
