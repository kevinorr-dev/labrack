"""The release archive: which release it is, and what is in it."""
import hashlib
import re
import tarfile

from . import Failure

STAMP = re.compile(r'^LABRACK_RELEASE="([A-Za-z0-9][A-Za-z0-9._+-]*)"$', re.M)


def digest(path):
    found = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(1 << 20):
            found.update(chunk)
    return found.hexdigest()


class Archive:
    """`file` is the verified archive, and `tree` the directory with bin/, node/ and ansible/ that came out of it."""

    def __init__(self, file, tree):
        self.file, self.tree, self.sha256 = file, tree, digest(file)

    @property
    def strip(self):
        """How many directories are around the tree inside the archive: GitHub's own archives have one.

        Only the archive tells, because on another machine it was unpacked without them.
        """
        with tarfile.open(self.file) as tar:
            found = [name.count("/") - 1 for name in tar.getnames() if f"/{name}".endswith("/node/__main__.py")]
        if not found:
            raise Failure("the archive holds no node/")
        return min(found)

    @property
    def release(self):
        """The release that its bin/labrack was stamped with. Anything else gets a version below every release."""
        stamp = STAMP.search((self.tree / "bin/labrack").read_text())
        return stamp[1] if stamp else f"v0.0.0-archive-{self.sha256[:12]}"

    def check_app(self, app):
        known = sorted(path.stem for path in self.tree.glob("ansible/roles/*/*/apps/*.yml"))
        if app not in known:
            raise Failure(f"there is no app {app}; this release has {', '.join(known)}" if app else
                          f"name an app: {', '.join(known)}")
