"""ssh.SSH without a network: the nodes of a fake cluster, on which `node/` runs in this process."""
import contextlib
import shutil
import tempfile
from pathlib import Path

from fake.proxmox import Proxmox, unpack
from node import Failure, archive, cli, jobs


class SSH:
    """`target` is the name of a node, or None for the machine that this runs on. `open_directories` are those that
    nobody has closed yet."""
    open_directories = []

    def __init__(self, cluster, target):
        self.cluster, self.target = cluster, target
        self.damage = lambda content: content  # what happens to a file on its way back
        self.lost = False  # whether the connection fails when a job starts

    def to_node(self, name, address):
        assert self.cluster.nodes[name] == address
        return SSH(self.cluster, name)

    def open(self, file, sha256, strip):
        directory = tempfile.mkdtemp(prefix="labrack-fake-")
        self.open_directories.append(directory)
        shutil.copy(file, f"{directory}/archive")
        for name, content in unpack(Path(file).read_bytes(), strip).items():
            path = Path(directory, "tree", name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return directory

    def put(self, directory, name, source):
        shutil.copy(source, f"{directory}/{name}")

    def fetch(self, directory, name, out):
        out.write(self.damage(Path(directory, name).read_bytes()) if name.startswith("bundle")
                  else Path(directory, name).read_bytes())
        out.flush()
        return True

    def run(self, directory, arguments, environ):
        if self.lost:
            return 255
        work = Path(directory)
        node = jobs.Node(Proxmox(self.cluster, self.target), archive.Archive(work / "archive", work / "tree"), work,
                         environ)
        try:
            return cli.job(cli.parse(["--work", directory, "--job", *arguments], {}, "", "labrack.env"), node)
        except Failure as problem:
            self.said = str(problem)
            return 1

    def close(self, directory):
        self.open_directories.remove(directory)
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(directory)
        return True
