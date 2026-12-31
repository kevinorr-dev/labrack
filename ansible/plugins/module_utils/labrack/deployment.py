"""From `applying` to the end of an operation: deploy the target, verify it, and record it."""
from . import backups, engines, instance, paths, state


def deploy(inst, target, engine):
    """From `applying` to the end, which `update` and `restore` share.

    An update that has been verified is finished, not undone, so its last deploy has a stage of its own, `committed`.
    A restore can be undone until its operation ends: its last deploy still belongs to `verifying`.
    """
    variables = inst.variables(engine, target["app_version"], target["artifacts"])
    inst.play("update", "apply", engine, **variables)
    inst.stage("verifying")
    inst.play("update", "verify", engine, **variables)
    if inst.operation["kind"] == "update":
        inst.stage("committed")
    commit(inst)


def commit(inst):
    """Finish a verified operation. Recovery repeats this for an update that is `committed`."""
    target = inst.operation["target"]
    engine = paths.ENGINES / target["engine_release"]
    inst.play("update", "commit", engine, **inst.variables(engine, target["app_version"], target["artifacts"]))
    engines.update_shim(engine)
    inst.finish(**target, status="installed", updated_at=state.now())
    backups.prune_bundles(inst)
    result = f"finished; {instance.current(inst)}"
    prune(inst)
    return result


def prune(inst):
    """Last, because it can remove the engine and runtime this process runs from."""
    with instance.warned("unused engines were not removed"):
        engines.prune()
