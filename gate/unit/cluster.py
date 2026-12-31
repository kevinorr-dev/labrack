"""`labrack` in this process: typed on a node of a fake cluster, or where one is reached over a fake SSH."""
import contextlib
import io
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
        (self.work / "tree/bin").mkdir(parents=True)
        (self.work / "tree/bin/labrack").write_text('LABRACK_RELEASE="v0.1.0"\n')
        manifest = self.work / "tree/ansible/roles/email-testing/mailpit/apps/mailpit.yml"
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        (self.work / "archive").write_bytes(b"archive")
        self.connections = []
        self.addCleanup(lambda: self.assertEqual(SSH.open_directories, []))

    def remote(self, target):
        self.connections.append(SSH(self.cluster, target))
        return self.connections[-1]

    def labrack(self, *words, environ=None, file=""):
        """Run a command on node one, or over SSH with --pve-host. Returns what it printed."""
        args = cli.parse(words, environ or {}, file, "labrack.env")
        node = jobs.Node(None if args.pve_host else Proxmox(self.cluster, "one"),
                         archive.Archive(self.work / "archive", self.work / "tree"), self.work, {})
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
