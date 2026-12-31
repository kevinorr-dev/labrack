"""Bring an instance back from an operation that failed or was cut off, and settle that before the next one."""
import contextlib
import shutil
from pathlib import Path

from . import Failure, backups, containers, deployment, engines, instance, interrupts, paths, place, say, state


class RecoveryFailed(Failure):
    pass


def settle(inst, allow_failed=False, retry_failed=False):
    """Before a command changes an instance: refuse while another runs, and first recover an interrupted one."""
    while operation := inst.operation:  # undoing one can lead back to a failed recovery from before it
        if state.is_active(operation):
            raise Failure(f"{inst.label}: {operation['kind']} is running ({operation['stage']}, "
                          f"PID {operation['owner']['pid']})")
        if operation["stage"] == "recovery_failed" and not retry_failed:
            if allow_failed:
                return
            raise Failure(f"{inst.label}: recovery failed before: {operation.get('error')}. Fix the cause and run "
                          f"`rack recover`, or `rack restore` a bundle from {inst.backups}")
        say(f"{inst.label}: {operation['kind']} was interrupted during "
            f"{operation.get('failed_stage') or operation['stage']}")
        say(f"{inst.label}: {recover(inst, interrupted=True)}")
    if not retry_failed and (new_release := (inst.state or {}).get("engine_release")) and new_release != inst.release:
        instance.hand_over(inst, new_release)


def recover(inst, interrupted=False):
    """Bring an instance back from its unfinished operation, whether it failed just now or was cut off.

    Returns what was done. Every step can be repeated, so recovery can itself be interrupted.
    """
    with interrupts.uninterrupted(), inst.recovery():
        operation = inst.operation
        kind, stage = operation["kind"], operation["stage"]
        claimed = True
        try:
            inst.take_over()
        except OSError:
            if stage != "backing_up":
                raise
            claimed = False
        if claimed:
            state.kill_orphans(operation["id"])
        try:
            if kind == "remove":
                return finish_remove(inst)
            if kind == "install":
                return undo_install(inst, interrupted)
            if stage == "committed":
                return deployment.commit(inst)
            if kind == "backup" or stage in ("preflight", "backing_up"):
                return abandon(inst, claimed)
            return roll_back(inst)
        except Exception as error:
            operation = inst.operation
            if not operation:
                raise
            unwritable = kind == "install" and isinstance(error, OSError)  # it changed no data, so the app can go on
            if operation["stage"] not in ("applying", "verifying", "recovery_failed") or unwritable:
                raise RecoveryFailed(f"{inst.label}: recovery is not finished: {error}. "
                                     "Run `rack recover` to try again") from error
            try:
                containers.stop(inst.outside.docker, inst.project)
                stopped = "the app is stopped"
            except Failure as problem:
                stopped = f"the app could NOT be stopped: {problem}"
            try:  # after the stop, because a full disk refuses this
                inst.mark(status="recovery_failed", stage="recovery_failed", error=str(error),
                          failed_stage=operation.get("failed_stage") or operation["stage"])
            except (Failure, OSError) as problem:
                stopped += f"; state.json could not be updated: {problem}"
            kept = f"; its data is in {operation['backup']['path']}" if operation.get("backup") else ""
            raise RecoveryFailed(f"{inst.label}: recovery_failed: {error}; {stopped}{kept}") from error


def discard(inst):
    """Remove unfinished output and start again what the operation stopped."""
    operation = inst.operation
    published = operation.get("published")
    try:
        if published and place.identity(published["path"]) == published["identity"]:
            Path(published["path"]).unlink(missing_ok=True)
        if operation.get("part"):
            Path(operation["part"]).unlink(missing_ok=True)
        shutil.rmtree(engines.staging(operation["id"]), ignore_errors=True)
    finally:  # the app doesn't wait for a file that can't be removed
        containers.start(inst.outside.docker, operation.get("stopped") or [])


def abandon(inst, claimed):
    """Drop an operation that has not changed the app yet."""
    operation = inst.operation
    if claimed:
        discard(inst)
    else:
        # No space for a claim. Check again under the same lock every claimant takes, and keep it through
        # the restart. delete() and give_up() do their own comparison before changing state.
        with state.locked(paths.APPS):
            inst.check_unchanged()
            state.kill_orphans(operation["id"])
            discard(inst)
    if operation["created_instance"]:
        inst.delete()
        return f"{operation['kind']} abandoned, nothing was changed"
    inst.give_up()
    return f"{operation['kind']} abandoned; {instance.current(inst)}"


def roll_back(inst):
    """Put back the data from the verified backup, and the version and engine that state.json still names."""
    operation = inst.operation
    containers.stop(inst.outside.docker, inst.project)
    for name, target in (operation.get("mounts") or {}).items():
        if place.withdraw(target, inst.old(), name):
            say(f"{inst.label}: warning: {target} holds files that this restore did not put there, or that have "
                "changed since; they were left as they are")
    redeploy = operation["prior_status"] == "installed"
    saved = operation.get("backup")
    common = {"labrack_old": str(inst.old()), "labrack_staging": str(inst.staging()), "labrack_mounts": {},
              "labrack_redeploy": redeploy, "labrack_project": inst.project, "labrack_dir": str(inst.dir)}
    if saved:
        inst.play("restore", "unpack-rollback", **common, labrack_bundle_path=saved["path"],
                  labrack_bundle_sha256=saved["sha256"])
        variables = inst.variables(inst.engine, inst.state.get("app_version"), inst.state.get("artifacts"),
                                   inst.staging()) if redeploy else {}
        inst.play("restore", "rollback", **variables | common)
    else:
        inst.play("restore", "undo", **common)
    inst.give_up()
    backups.prune_bundles(inst)
    return f"rolled back; {instance.current(inst)}"


def undo_install(inst, interrupted):
    """An install that didn't finish: remove a new app's containers, and deploy an installed one again."""
    operation = inst.operation
    if operation.get("failed_before"):
        containers.stop(inst.outside.docker, inst.project)
        inst.give_up()
        return instance.current(inst)
    if operation["prior_status"] == "installed":
        if interrupted:
            inst.play("install", "deploy",
                      **inst.variables(inst.engine, inst.state["app_version"], inst.state["artifacts"]))
            inst.finish(status="installed")
            return f"deployed again; {instance.current(inst)}"
        inst.finish(status="installed")
        return "correct settings.yml or secrets.yml and run `rack install` again"
    if inst.outside.docker.is_installed():
        inst.play("remove", "remove", labrack_project=inst.project, labrack_dir=str(inst.dir))
    inst.finish(status=operation["prior_status"])
    return "the app is not installed; its containers were removed"


def finish_remove(inst):
    operation = inst.operation
    if operation["stage"] != "purging" and (inst.outside.docker.is_installed() or inst.state.get("app_version")):
        inst.play("remove", "remove", labrack_project=inst.project, labrack_dir=str(inst.dir))
    if not operation["purge"]:
        inst.finish(status="removed" if inst.state.get("app_version") else "new")
        return f"removed; its data and backups are still in {inst.dir}"
    if operation["stage"] != "purging":
        inst.stage("purging")
    inst.delete()
    return "removed, with its data and backups"


@contextlib.contextmanager
def guarded(inst):
    """Run an operation's body. If it fails or is interrupted, recover, then report both."""
    try:
        yield
    except Exception as error:
        operation = inst.operation
        if not operation:
            raise
        kind, stage = operation["kind"], operation["stage"]
        say(f"{inst.label}: {kind} failed during {stage}: {error}")
        outcome = recover(inst)  # a RecoveryFailed says more than the first error
        raise Failure(f"{inst.label}: {kind} failed during {stage}: {error}; {outcome}") from error


def recover_command(inst, args):
    if not inst.operation:
        say(f"{inst.label}: nothing to recover")
    settle(inst, retry_failed=True)
