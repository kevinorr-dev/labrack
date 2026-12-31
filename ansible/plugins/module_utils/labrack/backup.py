"""`rack backup`: a verified bundle of an instance, wherever the operator wants it."""
import os
import secrets
import shutil
from pathlib import Path

from . import Failure, backups, bundle, checks, containers, instance, paths, recovery, say


def backup(inst, args):
    if args.check:
        if inst.operation:
            raise Failure(f"{inst.label}: {inst.operation['kind']} is not finished")
    else:
        recovery.settle(inst)
        if inst.state is None:
            raise Failure(f"no app instance {inst.label}")
    if not inst.state.get("app_version") or not inst.state.get("artifacts"):
        raise Failure(f"{inst.label} was never installed, so a backup of it would name no version to restore; "
                      "run `rack install` first")
    external = checks.check_restorable(inst)
    if not inst.data.is_dir():
        raise Failure(f"{inst.label} has no data to back up")
    size = bundle.tree_size(inst.data)
    if args.include_mounts:
        size += sum(bundle.tree_size(path) for path in external.values())
    elif external:
        say("not included (see --include-mounts): " + ", ".join(sorted(external.values())))
    final = Path(args.output).absolute() if args.output else inst.backups
    if final.is_dir() or not args.output:
        final = final / f"manual-{inst.app}-{inst.name}-{instance.timestamp()}.tar.zst"
    target, own = final.parent.resolve(), inst.backups.resolve()
    if backups.AUTOMATIC.fullmatch(final.name) and target == own:
        raise Failure(f"{final.name} is a name for automatic backups, which are deleted when newer ones exist; "
                      "use another")
    if os.path.lexists(final):
        raise Failure(f"{final} exists already")
    if args.output and not final.parent.is_dir():
        raise Failure(f"{final.parent} is not a directory")
    for tree in (inst.data, *(map(Path, external.values()) if args.include_mounts else ())):
        if tree.exists() and (tree.resolve() in final.resolve().parents or final.resolve() == tree.resolve()):
            raise Failure(f"{final} is inside the data being backed up")
    for managed in (paths.OPT, paths.LOGS):
        if target.is_relative_to(managed.resolve()) and not target.is_relative_to(own):
            raise Failure(f"{final} is in {managed}, which rack manages, and could be deleted there; "
                          f"use {inst.backups} or a directory outside {managed}")
    checks.check_space(inst, backup=size)
    if args.output and shutil.disk_usage(final.parent).free < size:
        raise Failure(f"{final.parent} has less than the {(size >> 20) + 1} MiB free that this can take")
    if args.check:
        print(f"backup: {inst.label}, {inst.state['app_version']}, {size} bytes "
              f"before compression, to {final.parent}")
        return
    part = final.with_name(f".rack-{secrets.token_hex(8)}.part")  # another instance may be writing the same output
    inst.begin("backup", "backing_up", part=str(part))
    with recovery.guarded(inst):
        # Another operation may have come and gone since the checks above, and left state.json as it was. What it can
        # change for a while, such as which containers run, counts only from here on.
        if checks.check_restorable(inst) != external:
            raise Failure("the host directories in settings.yml changed in the meantime; try again")
        running = inst.outside.docker.running(inst.project)
        backups.defaults_written(inst)
        if args.stop:
            inst.mark(stopped=running)
            containers.stop(inst.outside.docker, inst.project)
        backups.write_bundle(inst, "manual", live=bool(running) and not args.stop,
                     mounts=external if args.include_mounts else {})
        if args.stop:
            containers.start(inst.outside.docker, running)
        backups.publish_bundle(inst, final)
        inst.finish()
    backups.prune_bundles(inst)
    say(f"{inst.label}: backed up to {final}")
