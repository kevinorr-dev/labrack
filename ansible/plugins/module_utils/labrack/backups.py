"""The bundles that rack writes for an instance: writing one, giving it its name, and removing old ones."""
import os
import re
from pathlib import Path

from . import Failure, containers, instance, manifest as manifests, place, say, state

STAMP = r"\d{8}T\d{12}Z"  # what timestamp() gives
AUTOMATIC = re.compile(rf"pre-(?:update|restore)-{STAMP}\.tar\.zst")  # only the engine writes a bundle of this name
KEEP_BUNDLES = 3


def bundle_meta(inst, kind, mounts):
    manifest, _ = manifests.load(inst.engine, inst.app)
    upstream = manifest["upstream"]
    if isinstance(upstream, str):
        origin = f"https://github.com/{upstream}"
    else:
        origin = upstream.get("url") or upstream["image"]
    return {"app": inst.app, "instance": inst.name, "kind": kind, "source_origin": origin,
            "app_version": inst.state.get("app_version"), "artifacts": inst.state.get("artifacts") or {},
            "engine_release": inst.state["engine_release"], "created_at": state.now(), "mounts": mounts}


def defaults_written(inst):
    """Give an instance the files it can't do without."""
    inst.data.mkdir(0o750, exist_ok=True)
    inst.backups.mkdir(0o700, exist_ok=True)
    for name, text in (("settings.yml", "# This instance's settings. The app's README lists them.\n{}\n"),
                       ("secrets.yml", "{}\n")):
        path = inst.dir / name
        if not path.exists():
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
                file.write(text)
        path.chmod(0o600)
        if os.geteuid() == 0:
            os.chown(path, 0, 0)


def write_bundle(inst, kind, live, mounts=None):
    """Write and verify the bundle at the operation's `part` path. Returns its digest."""
    mounts = mounts or {}
    variables = inst.variables(inst.engine) if live else {
        "labrack_dir": str(inst.dir), "labrack_role": str(manifests.find(inst.engine, inst.app).parent.parent)}
    made = inst.play("backup", "backup", **variables, labrack_live=live, labrack_mounts=mounts,
                     labrack_staging=str(inst.staging()), labrack_bundle_path=inst.operation["part"],
                     labrack_bundle_meta=bundle_meta(inst, kind, mounts))["bundle"]
    for warning in made["warnings"]:
        say(f"warning: {warning}")
    return made


def publish_bundle(inst, final):
    """Give the verified .part file its final name.

    What is about to get the name is recorded first, so that abandon() can take it back. It may not get the name, or
    lose it to another writer, so the record says which file it is: one with the same content can be someone else's.
    """
    inst.mark(published={"path": str(final), "identity": place.identity(inst.operation["part"])})
    try:
        place.publish(inst.operation["part"], final)
    except FileExistsError:
        raise Failure(f"{final} exists already") from None
    state.sync_dir(Path(final).parent)


def retract_bundle(inst):
    """Publication can leave either name or both. Only take back the file we recorded before publishing."""
    operation = inst.operation
    published = operation["published"]
    final, part = Path(published["path"]), Path(operation["part"])
    private = f".labrack-withdraw-{operation['id']}"
    if final.parent == inst.backups and inst.backups.stat().st_dev == inst.dir.stat().st_dev:
        # Use the existing private instance directory. There may be no space to create another one.
        place.retract(final, published["identity"], inst.dir / private)
        place.retract(part, published["identity"], inst.dir / f"{private}-part")
    else:
        with place.holding(final.parent / private) as saved:
            place.retract(final, published["identity"], saved / "bundle")
            place.retract(part, published["identity"], saved / "part")


def automatic_backup(inst, kind):
    """Stop the app and back it up before something that may have to be undone."""
    defaults_written(inst)
    final = inst.backups / f"{kind}-{instance.timestamp()}.tar.zst"
    running = inst.outside.docker.running(inst.project)
    inst.stage("backing_up", part=f"{final}.part", stopped=running)
    containers.stop(inst.outside.docker, inst.project)
    made = write_bundle(inst, kind, live=False)
    publish_bundle(inst, final)
    inst.mark(backup={"path": str(final), "sha256": made["sha256"]}, backup_verified=True)
    say(f"{inst.label}: verified backup {final}")


def prune_bundles(inst):
    """Keep the newest automatic pre-update bundles, and any that an unfinished operation needs."""
    with instance.warned("older automatic backups were not removed"), inst.unfinished() as unfinished:
        needed = [(operation.get("backup") or {}).get("path") for operation in unfinished]
        automatic = [path for path in inst.backups.glob("pre-update-*") if AUTOMATIC.fullmatch(path.name)]
        for old in sorted(automatic)[:-KEEP_BUNDLES]:
            if str(old) not in needed:
                old.unlink()
