"""`rack update`: find what is newest, and move an instance to it or leave it as it was."""
import json
import sys

from . import (
    Failure, backups, bundle, checks, deployment, engines, instance, manifest as manifests, paths, recovery, say,
    state, versions,
)


def resolve(inst, app, engine, log):
    manifest, _ = manifests.load(inst.engine, inst.app)
    repository = json.loads((inst.engine / "ansible/engine.json").read_text())["repository"]
    playbook = "update" if inst.is_installed() else "install"
    found = inst.play(playbook, "resolve", log=log, labrack_resolve_app=app, labrack_resolve_engine=engine,
                      labrack_upstream=manifest["upstream"], labrack_components=manifest["components"],
                      labrack_engine_repository=repository)
    for tag in (found.get("app") or {}).get("ignored_tags", []):
        say(f"warning: upstream release {tag} is not a version, so it was not considered")
    return found


def is_older(new, installed):
    """By SemVer, or by Debian's order for a package version."""
    one, two = versions.semver(new), versions.semver(installed)
    if one is None or two is None:
        return versions.debian_compare(new, installed) < 0
    return one < two


def plan_update(inst, args, log):
    """What an update would change: the target, and lines that describe it."""
    current_state, lines = inst.state, []
    found = resolve(inst, app=not args.engine_only, engine=not args.app_only, log=log)
    target = {key: current_state[key] for key in ("engine_release", "app_version", "artifacts")}
    if args.app_only:
        lines.append(f"engine: {inst.release} (kept: --app-only)")
    elif not found.get("engine"):
        lines.append(f"engine: {inst.release} (kept: no production release)")
    else:
        newest = found["engine"]["release"]
        installed, offered = versions.semver(inst.release), versions.semver(newest)
        if installed is None:
            raise Failure(f"the installed engine {inst.release} is not a release, so {newest} can't be compared "
                          "with it; use --app-only to update only the app")
        if offered > installed:
            target["engine_release"] = newest
            lines.append(f"engine: {inst.release} -> {newest}")
        else:
            lines.append(f"engine: {inst.release} (current; the newest release is {newest})")
    before = instance.described(current_state["app_version"], current_state["artifacts"])
    if args.engine_only:
        lines.append(f"app: {before} (kept: --engine-only)")
        return target, found, lines
    app = found["app"]
    if is_older(app["app_version"], current_state["app_version"]):
        raise Failure(f"upstream's newest stable release is {app['app_version']}, older than the installed "
                      f"{current_state['app_version']}; refusing to go back")
    if app["artifacts"] != current_state["artifacts"] or app["app_version"] != current_state["app_version"]:
        target.update(app_version=app["app_version"], artifacts=app["artifacts"])
        lines.append(f"app: {before} -> {instance.described(app['app_version'], app['artifacts'])}")
    else:
        lines.append(f"app: {before} (current)")
    return target, found, lines


def preflight(inst, args, log):
    checks.check_mount(inst)
    target, found, lines = plan_update(inst, args, log)
    if any(target[key] != inst.state[key] for key in target):
        # This engine has to take the settings and secrets if the update is undone, and the new one if it isn't. A new
        # engine that isn't here yet checks them once it has been downloaded, which --check doesn't do.
        for engine in (inst.engine, paths.ENGINES / target["engine_release"]):
            if engine.exists():
                inst.variables(engine)
    images = (found.get("app") or {}).get("download_size", 0) if target["artifacts"] != inst.state["artifacts"] else 0
    images += found["engine"]["size"] if target["engine_release"] != inst.release else 0
    checks.check_space(inst, backup=bundle.tree_size(inst.data), images=images)
    return target, found, lines


def confirmed():
    print("Update now? [y/N] ", end="", flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def update(inst, args):
    if args.check:
        if inst.operation:
            running = state.is_active(inst.operation)
            raise Failure(f"{inst.label}: {inst.operation['kind']} "
                          + ("is running" if running else "did not finish; run `rack recover` first"))
    else:
        recovery.settle(inst)
    if not inst.is_installed():
        raise Failure(f"{inst.label} is not installed; run `rack install`")
    if args.check:
        _, found, lines = preflight(inst, args, log=False)
        print("\n".join(lines))
        return
    inst.begin("update", "preflight")
    with recovery.guarded(inst):
        target, found, lines = preflight(inst, args, log=True)
        print("\n".join(lines), flush=True)
        changed = any(target[key] != inst.state[key] for key in target)
        if not changed or args.prompt and not confirmed():
            inst.finish()
            if changed:
                raise Failure("not updated: the answer was not yes")
            say(f"{inst.label}: up to date")
            return
        engine = inst.engine
        inst.mark(target=target)
        if target["engine_release"] != inst.release:
            engine = engines.install(found["engine"], inst.operation["id"], inst.outside.web, inst.outside.ansible)
        variables = inst.variables(engine, target["app_version"], target["artifacts"])
        if target["artifacts"] != inst.state["artifacts"]:
            inst.play("update", "pull", engine, **variables)
        backups.automatic_backup(inst, "pre-update")
        inst.stage("applying", target=target)
        deployment.deploy(inst, target, engine)
    say(f"{inst.label}: updated to {instance.current(inst).removeprefix('the app is on ')} with engine "
        f"{inst.state['engine_release']}")
