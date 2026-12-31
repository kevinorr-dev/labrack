"""The part of each command that runs on the node that has the guest."""
from typing import NamedTuple

from . import backup, remove, resume, settings, up, update

JOBS = {"up": up.up, "resume": resume.resume, "update": update.update, "backup": backup.backup,
        "remove": remove.remove}
MIRRORS = ("LABRACK_GITHUB_API", "LABRACK_DOCKER_HUB")  # what `rack` takes from its environment: ansible/README.md


class Node(NamedTuple):
    pve: object  # proxmox.Proxmox
    archive: object  # archive.Archive
    work: object  # the temporary directory
    mirrors: dict  # those of MIRRORS that are set


def run(args, node):
    """Run a job with the defaults filled in."""
    filled = settings.with_defaults({name: getattr(args, name) for name in settings.CHECKS})
    return JOBS[args.command](type(args)(**{**vars(args), **filled}), node)
