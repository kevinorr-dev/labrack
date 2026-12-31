"""The command line of `rack-engine`: what it takes, and which command, instance and engine that means."""
import argparse
import os
import signal
import sys
from pathlib import Path

from . import Failure, HandOver, runtime, say


def arguments():
    parser = argparse.ArgumentParser(prog="rack", description="Operate the apps Labrack installed in this guest.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, text):
        # bin/rack knows only the full names of options, so a shortened one would say something else to each.
        command = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        command.add_argument("--app", help="app ID; not needed when the guest has one instance")
        command.add_argument("--instance", help="instance name (default: default)")
        return command

    add("install", "Install an app, or apply its changed settings.yml. An installed app keeps its version.")
    add("status", "Show every instance, or one.").add_argument(
        "--json", action="store_true", help="print one JSON object for each instance")
    command = add("update", "Update an app and its engine, and go back if the new version doesn't work.")
    command.add_argument("--check", action="store_true", help="show what would change, and change nothing")
    command.add_argument("--prompt", action="store_true", help="show what would change, and ask before doing it")
    only = command.add_mutually_exclusive_group()
    only.add_argument("--app-only", action="store_true", help="keep the installed engine")
    only.add_argument("--engine-only", action="store_true", help="keep the installed app version")
    command = add("backup", "Write a verified bundle of an app's data, settings and secrets.")
    command.add_argument("--output", help="file or directory to write (default: the instance's backups/)")
    command.add_argument("--stop", action="store_true", help="stop the app while its data is copied")
    command.add_argument("--include-mounts", action="store_true", help="include the host directories it uses")
    command.add_argument("--check", action="store_true", help="show what would be saved, and write nothing")
    command = add("restore", "Replace an instance's data, settings, secrets and version with a bundle's.")
    command.add_argument("bundle")
    command.add_argument("--map-path", action="append", default=[], metavar="OLD=NEW",
                         help="use NEW for a host directory the bundle's settings call OLD")
    command = add("remove", "Remove an app's containers. Its data and backups stay.")
    command.add_argument("--purge-data", action="store_true", help="delete the whole instance, with its backups")
    add("recover", "Finish or undo an operation that was interrupted.")
    add("prepare", "Build this engine's Ansible runtime, which every other command does when it is missing.")
    return parser


def prepared(args, engine, outside):
    """Refuse arguments that say nothing, and see that the engine has its Ansible, which the commands run on."""
    for name in ("app", "instance", "output"):
        if getattr(args, name, None) == "":  # most likely an unset variable, which must not stand for the default
            raise Failure(f"--{name} is empty: give a value, or leave --{name} out")
    os.umask(0o077)
    if args.command != "status" and not getattr(args, "check", False):
        outside.ansible.ensure(engine)
    if args.command != "prepare" and not runtime.is_ready(engine):
        raise Failure(f"engine {engine.name} has no Ansible runtime; run `rack prepare`")


def run(args, engine, outside):
    """Run a command on its instance, or raise HandOver when that belongs to another engine."""
    from . import backup, bundle, install, instance, interrupts, recovery, remove, restore, status, update  # PyYAML
    commands = {"install": install.install, "status": status.status, "update": update.update, "backup": backup.backup,
                "restore": restore.restore, "remove": remove.remove, "recover": recovery.recover_command}
    if not args.app and args.command == "restore":
        if not Path(args.bundle).is_file():
            raise Failure(f"{args.bundle}: no such bundle")
        if not outside.zstd.is_installed():
            instance.Instance("labrack", "guest", engine, outside).play("install", "packages", log=False)
        args.app = bundle.read(Path(args.bundle).absolute(), outside.zstd)["app"]
    if not args.app:
        raise Failure("name the app with --app")
    inst = instance.Instance(args.app, "default" if args.instance is None else args.instance, engine, outside)
    release = (inst.state or {}).get("engine_release") or engine.name
    if release != engine.name:
        instance.hand_over(inst, release)
    if inst.state is None and args.command not in ("install", "restore"):
        raise Failure(f"no app instance {inst.label}")
    for number in interrupts.SIGNALS:
        signal.signal(number, interrupts.on_signal)
    commands[args.command](inst, args)


def main(engine):
    """This process's command, from its arguments to its exit code."""
    failure = None
    try:
        _main(engine, sys.argv[1:])
    except (Failure, OSError) as problem:
        failure = problem
    try:
        sys.stdout.flush()
    except OSError as problem:
        failure = failure or f"the command ended, but its output could not be written: {problem}"
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # else Python tries again, and exits with 120
    if failure:
        sys.exit(f"rack: {failure}")


def _main(engine, given):
    from . import outside
    args, reached = arguments().parse_args(given), outside.real()
    named = bool(args.app)
    prepared(args, engine, reached)
    if args.command == "prepare":
        say(f"engine {engine.name} is ready: {runtime.path(engine)}")
        return
    if Path(sys.prefix) != runtime.path(engine) / "venv":
        python = str(runtime.python(engine))
        os.execv(python, [python, str(engine / "bin/rack-engine"), *given])
    try:
        run(args, engine, reached)
    except HandOver as other:
        sys.stdout.flush()
        os.execv(other.program, [str(other.program), *given, *([] if named or not args.app else ["--app", args.app])])
