"""`labrack` in this process: typed on a node of a fake cluster, or where one is reached over a fake SSH."""
import contextlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fake.proxmox import Cluster, Proxmox
from fake.ssh import SSH
from node import Failure, archive, cli, jobs, up


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(Path, "home", lambda: self.dir / "home"))
        self.enterContext(patch.object(up, "ADDRESS_TIMEOUT", 0.01))
        self.cluster = Cluster("one", "two")
        self.work = self.dir / "work"
        self.unpacked()
        self.connections = []
        self.addCleanup(lambda: self.assertEqual(SSH.open_directories, []))

    def unpacked(self, around="."):
        """What bin/labrack leaves of an archive: the file, and its tree, inside the directory that is `around` it."""
        self.tree = self.work / "tree" / around
        for name, text in (("bin/labrack", 'LABRACK_RELEASE="v0.1.0"\n'), ("bin/rack", ""), ("bin/rack-engine", ""),
                           ("node/__main__.py", ""), ("ansible/roles/email-testing/mailpit/apps/mailpit.yml", "")):
            path = self.tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        with tarfile.open(self.work / "archive", "w:gz") as tar:
            for path in (self.work / "tree").iterdir():
                tar.add(path, path.name)

    def remote(self, target):
        self.connections.append(SSH(self.cluster, target))
        return self.connections[-1]

    def labrack(self, *words, environ=None, file=""):
        """Run a command on node one, or over SSH with --pve-host. Returns what it printed."""
        args = cli.parse(words, environ or {}, file, "labrack.env")
        node = jobs.Node(None if args.pve_host else Proxmox(self.cluster, "one"),
                         archive.Archive(self.work / "archive", self.tree), self.work, {})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.call(args, node, self.remote)
        return out.getvalue()

    def refuses(self, text, *words, **more):
        """It fails with this text, and no guest is another one than before."""
        before = self.cluster.snapshot()
        with self.assertRaises(Failure) as refused:
            self.labrack(*words, **more)
        self.assertRegex(str(refused.exception) or self.connections[-1].said, text)
        self.assertEqual(self.cluster.snapshot(), before)
