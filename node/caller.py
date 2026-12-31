"""The part of each command that runs where it was typed: questions, and the files that go to a node or come back."""
import os
import secrets
import sys
import time
from pathlib import Path

from . import Elsewhere, Failure, archive, say
from .backup import BUNDLE

KEPT = ".local/share/labrack/backups"  # in the home directory: where final backups go


class Caller:
    def __init__(self, place, to_node):
        """`place` is where the first job runs, and `to_node` makes the place for another node from an Elsewhere."""
        self.place, self.to_node = place, to_node

    def run(self, args, **changes):
        """Run a job, on the node that turns out to be the right one."""
        args = type(args)(**{**vars(args), **changes})
        source = args.restore if args.command == "up" else None
        for hops in range(2):
            try:
                if source:
                    args.restore = self.place.put("restore.tar.zst", source)
                return self.place.run(args)
            except Elsewhere as other:
                if hops:
                    raise Failure(f"the guest has moved to {other.name}; try again") from None
                self.place.close()
                self.place = self.to_node(other)
        return None

    def command(self, args):
        if args.command == "backup":
            final = destination(args.output)
            self.save(self.run(args), final)
        elif args.command == "remove":
            self.remove(args)
        elif args.command == "update" and args.prompt:
            self.run(args, check=True)
            if args.check:
                return
            if not confirmed("Update now?", args.yes):
                raise Failure("not updated: the answer was not yes")
            self.run(args)
        else:
            if args.command == "up" and args.restore and not Path(args.restore).is_file():
                raise Failure(f"{args.restore}: no such bundle")
            self.run(args)

    def remove(self, args):
        lost = "destroy guest" if args.destroy_guest else "delete the app's data and backups in guest" \
            if args.purge_data else None
        if lost and sys.stdin.isatty() and not confirmed(f"Really {lost} {args.vmid}?", args.yes):
            raise Failure("nothing was removed: the answer was not yes")
        if args.no_backup:
            self.run(args)
            return
        directory = Path.home() / KEPT
        directory.mkdir(0o700, parents=True, exist_ok=True)
        result = self.run(args, command="backup", final=True)
        if result["sha256"]:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            self.save(result, directory / f"{result['app']}-{result['instance']}-{args.vmid}-{stamp}.tar.zst")
        self.run(args)

    def save(self, result, final):
        """Fetch the job's bundle to its final name, which it gets only when it is the bundle that rack verified."""
        part = final.with_name(f".{final.name}.{secrets.token_hex(4)}.part")
        try:
            with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                self.place.fetch(BUNDLE, file)
                file.flush()
                os.fsync(file.fileno())
            found = archive.digest(part)
            if found != result["sha256"]:
                raise Failure(f"the backup was damaged on its way: SHA-256 is {found}, expected {result['sha256']}")
            os.link(part, final)  # unlike a rename, it never replaces a file
        except OSError as error:
            raise Failure(f"the backup could not be written to {final}: {error.strerror or error}") from None
        finally:
            part.unlink(missing_ok=True)
        say(f"verified backup {final}")


def destination(output):
    """Where a backup goes, refused before any work when it can't go there."""
    final = Path(output).expanduser().absolute()
    if final.is_dir():
        final = final / f"labrack-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.tar.zst"
    if os.path.lexists(final):
        raise Failure(f"{final} exists already")
    if not final.parent.is_dir():
        raise Failure(f"{final.parent} is not a directory")
    return final


def confirmed(question, yes):
    if yes:
        return True
    print(f"{question} [y/N] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")
