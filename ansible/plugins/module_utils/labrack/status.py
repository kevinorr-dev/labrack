"""`rack status`: what an instance is, runs and has."""
import json

from . import Failure, instance, manifest as manifests, state


def status(inst, args):
    found = {key: inst.state.get(key) for key in ("app", "instance", "engine_release", "app_version", "artifacts")}
    found |= {"app": inst.app, "instance": inst.name, "status": inst.state.get("status") or "new"}
    operation = inst.operation
    found["pending_operation"] = operation and {
        "kind": operation["kind"], "stage": operation["stage"], "started_at": operation["started_at"],
        "active": state.is_active(operation), "error": operation.get("error")}
    try:
        found["running"] = bool(inst.outside.docker.running(inst.project))
    except Failure as error:
        found |= {"running": None, "running_error": str(error)}
    found["ports"] = {}
    if (inst.dir / "settings.yml").exists():
        manifest, _ = manifests.load(inst.engine, inst.app)
        try:
            settings = manifests.settings(manifest, inst.dir / "settings.yml")
            found["ports"] = {name: {"port": settings[port["setting"]], "scheme": port["scheme"]}
                              for name, port in manifest["ports"].items()}
        except Failure as error:
            found["settings_error"] = str(error)
    found["backups"] = sorted(str(path) for path in inst.backups.glob("*.tar.zst"))
    if args.json:
        print(json.dumps(found))
        return
    running = {True: "running", False: "stopped", None: f"unknown ({found.get('running_error')})"}[found["running"]]
    version = instance.described(found["app_version"], found["artifacts"]) if found["app_version"] else "no version"
    print(f"{inst.label}: {found['status']}, {running}, {version}, engine {found['engine_release']}")
    for name, port in found["ports"].items():
        print(f"  {name}: port {port['port']} ({port['scheme']})")
    if "settings_error" in found:
        print(f"  settings: {found['settings_error']}")
    if operation:
        print(f"  {operation['kind']}: {operation['stage']}, "
              + ("in progress" if state.is_active(operation) else "not finished: run `rack recover`"))
    print(f"  backups: {len(found['backups'])} in {inst.backups}")
