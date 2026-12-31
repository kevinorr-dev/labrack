"""Where a job runs: on this machine when it is a node, or on another one over SSH. Both have the same methods."""
import json
import shutil
import tempfile

from . import Elsewhere, Failure, jobs, settings

ELSEWHERE = 75  # the exit code of a job that belongs to another node; its result says to which
RESULT = "result.json"


class Here:
    def __init__(self, node):
        self.node = node

    def put(self, name, source):
        return str(source)

    def run(self, args):
        return jobs.run(args, self.node)

    def fetch(self, name, out):
        with open(self.node.work / name, "rb") as file:
            shutil.copyfileobj(file, out)

    def close(self):
        pass


class There:
    def __init__(self, ssh, archive, mirrors):
        self.ssh, self.mirrors = ssh, mirrors
        self.directory = ssh.open(archive.file, archive.sha256, archive.strip)

    def put(self, name, source):
        self.ssh.put(self.directory, name, source)
        return f"{self.directory}/{name}"

    def run(self, args):
        code = self.ssh.run(self.directory, words(args), self.mirrors)
        if code not in (0, ELSEWHERE):
            raise Ended(code)
        with tempfile.TemporaryFile() as out:
            self.fetch(RESULT, out)
            out.seek(0)
            result = json.loads(out.read())
        if code == ELSEWHERE:
            raise Elsewhere(result["node"], result["address"])
        return result

    def fetch(self, name, out):
        if not self.ssh.fetch(self.directory, name, out):
            raise Failure(f"{self.ssh.target}: {name} could not be copied from there")

    def close(self):
        self.ssh.close(self.directory)


class Ended(Failure):
    """A job that failed there and has said why, or a connection that was lost."""

    def __init__(self, code):
        super().__init__("the connection was lost; a guest that was already at work goes on, and "
                         "`labrack resume --vmid <id>` follows it" if code == 255 else "")
        self.code = code


CALLERS = ("command", "app", "pve_host", "archive", "ref", "sha256", "channel", "yes", "output", "prompt", "no_backup",
           "work", "job")


def words(args):
    """The command line for a job: these arguments without what only the caller needs, or this command has no flag for."""
    without = CALLERS if args.command == "up" else CALLERS + settings.NEW_GUEST
    found = [args.command, *([args.app] if args.app else [])]
    for name, value in sorted(vars(args).items()):
        if name in without or value is None or value is False:
            continue
        found.append(f"--{name.replace('_', '-')}" + ("" if value is True else f"={value}"))
    return found
