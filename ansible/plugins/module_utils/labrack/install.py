"""`rack install`: a new instance on the newest release, or an installed one with its changed settings."""
from . import backups, checks, instance, manifest as manifests, recovery, say, state, update


def target_text(target):
    return {"version": target["app_version"], "artifacts": target["artifacts"]}


def install(inst, args):
    recovery.settle(inst, allow_failed=(inst.operation or {}).get("kind") == "install")
    manifest, _ = manifests.load(inst.engine, inst.app)
    for name, check in (("settings.yml", manifests.settings), ("secrets.yml", manifests.secrets)):
        if (inst.dir / name).exists():
            check(manifest, inst.dir / name)
    if inst.state and inst.state.get("app_version"):
        target = {key: inst.state[key] for key in ("app_version", "artifacts")}
    else:
        found = update.resolve(inst, app=True, engine=False, log=False)["app"]
        checks.check_space(inst, images=found["download_size"])
        target = {key: found[key] for key in ("app_version", "artifacts")}
    inst.begin("install", "applying", target=target)
    with recovery.guarded(inst):
        say(f"{inst.label}: installing {instance.described(**target_text(target))}")
        backups.defaults_written(inst)
        inst.play("install", "deploy", **inst.variables(inst.engine, target["app_version"], target["artifacts"]))
        inst.finish(**target, status="installed", updated_at=state.now())
    say(f"{inst.label}: installed {instance.described(**target_text(target))}")
