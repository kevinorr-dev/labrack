"""The command line of `labrack`, and what puts its parts together: the only place that makes the real classes."""
import argparse
import contextlib
import json
import os
import shutil
import sys
from pathlib import Path

from . import Elsewhere, Failure, Output, interrupts, jobs, places, settings, ssh
from .archive import Archive
from .caller import Caller
from .proxmox import Proxmox

HELP = {
    "vmid": "the guest's VMID", "node": "the cluster node of the guest (default: the one this runs on)",
    "instance": "instance name (default: default)", "pve-host": "do it on this Proxmox node, over SSH",
    "archive": "use this release archive, checked against --sha256 or the SHA256SUMS beside it",
    "ref": "use this commit of the repository, whose archive has the digest --sha256",
    "sha256": "the SHA-256 digest that the archive must have", "channel": "use the newest release of stable or rc",
    "name": "the guest's hostname (default: the app)", "target": "what to create (default: docker-lxc)",
    "storage": "storage for the guest's disk (default: the only one that takes containers)",
    "bridge": "network bridge (default: vmbr0)", "vlan": "VLAN tag",
    "ip": "dhcp (default), or <address>/<prefix>,gw=<gateway>[,dns=<server>]", "restore": "restore this backup instead of installing"}


def arguments():
    parser = argparse.ArgumentParser(prog="labrack", description="Install and operate self-hosted apps on Proxmox.",
                                     epilog="Each option can also be set as LABRACK_<OPTION> in the environment or in "
                                            "labrack.env.")
    parser.add_argument("--work", type=Path, help=argparse.SUPPRESS)  # bin/labrack's temporary directory
    parser.add_argument("--job", action="store_true", help=argparse.SUPPRESS)  # the node's part, for a caller elsewhere
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, text, *options):
        command = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        command.add_argument("app", nargs="?", help="app ID" + ("" if name == "up" else
                                                                "; not needed when the guest has one instance"))
        for option in ("vmid", "instance", "node", "pve-host", *options, "archive", "ref", "sha256", "channel"):
            command.add_argument(f"--{option}", help=HELP[option])
        command.add_argument("--yes", action="store_const", const="1", help="answer yes to every question")
        return command

    add("up", "Create a guest and install an app in it.", "name", "target", "storage", "bridge", "vlan", "ip",
        "restore")
    add("resume", "Follow what runs in a guest, or recover what was interrupted.")
    command = add("update", "Update an app and its engine. It goes back if the new version doesn't work.")
    command.add_argument("--check", action="store_true", help="show what would change, and change nothing")
    command.add_argument("--prompt", action="store_true", help="show what would change, and ask before doing it")
    command.add_argument("--app-only", action="store_true", help="keep the installed engine")
    command.add_argument("--engine-only", action="store_true", help="keep the installed app version")
    command = add("backup", "Save a verified bundle of an app's data, settings and secrets on this machine.")
    command.add_argument("--output", help="file or directory to write")
    command.add_argument("--final", action="store_true", help=argparse.SUPPRESS)
    command.add_argument("--destroy-guest", action="store_true", help=argparse.SUPPRESS)
    command.add_argument("--purge-data", action="store_true", help=argparse.SUPPRESS)
    command = add("remove", "Remove an app, after a final backup to this machine. Its data stays in the guest.")
    command.add_argument("--purge-data", action="store_true", help="delete its data and backups in the guest too")
    command.add_argument("--destroy-guest", action="store_true", help="destroy the guest")
    command.add_argument("--no-backup", action="store_true", help="skip the final backup")
    return parser


def parse(words, environ, file, path):
    args = arguments().parse_args(words)
    if args.command == "backup" and not args.job and not args.output:
        raise Failure("say where to write the backup, with --output")
    given = vars(args)
    given.update(settings.resolve(given, environ, file, path))
    return args


def settings_file(on_node):
    path = Path("/etc/labrack/labrack.env") if on_node else Path.home() / ".config/labrack/labrack.env"
    try:
        return path.read_text(), str(path)
    except FileNotFoundError:
        return "", str(path)


def job(args, node):
    """The node's part of a command for a caller elsewhere. Returns its exit code, and leaves its result in a file."""
    try:
        code, result = 0, jobs.run(args, node)
    except Elsewhere as other:
        code, result = places.ELSEWHERE, {"node": other.name, "address": other.address}
    (node.work / places.RESULT).write_text(json.dumps(result))
    return code


def call(args, node, remote):
    """A command where it was typed. `node` is this machine if it is one, and `remote` makes an SSH from a target."""
    def there(connection):
        return places.There(connection, node.archive, node.mirrors)

    def to_node(other):
        here = getattr(caller.place, "ssh", None)
        return there(here.to_node(other.name, other.address) if here else ssh.cluster_node(other.name, other.address))
    if args.pve_host:
        place = there(remote(args.pve_host))
    elif node.pve:
        place = places.Here(node)
    else:
        raise Failure("this is not a Proxmox node; name one with --pve-host")
    caller = Caller(place, to_node)
    try:
        caller.command(args)
    finally:
        with interrupts.deferred():
            caller.place.close()


def main(words):
    work = None
    try:
        on_node = bool(shutil.which("pvesh"))
        if words[:1] == ["--work"]:
            work = Path(words[1])
        args = parse(words, os.environ, *settings_file(on_node))
        if not work:
            raise Failure("start this with bin/labrack")
        interrupts.install(args.job)
        node = jobs.Node(Proxmox() if on_node else None, Archive(work / "archive", Path(__file__).resolve().parents[1]),
                         work, {name: os.environ[name] for name in jobs.MIRRORS if os.environ.get(name)})
        if args.job:
            return job(args, node)
        call(args, node, ssh.SSH)
        return 0
    except places.Ended as problem:
        if str(problem):
            print(f"labrack: {problem}", file=sys.stderr)
        return problem.code
    except (Failure, OSError) as problem:
        with contextlib.suppress(OSError):
            print(f"labrack: {problem}", file=sys.stderr, flush=True)
        return 1
    finally:
        # A job's directory belongs to its caller, unless that is gone.
        if work and ("--job" not in words[:3] or Output.lost):
            shutil.rmtree(work, ignore_errors=True)
