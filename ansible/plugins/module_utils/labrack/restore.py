"""`rack restore`: replace an instance with a bundle, which is trusted for its data and version only."""
import os
import re
from pathlib import Path

import yaml

from . import Failure, backups, bundle, checks, containers, deployment, instance, manifest as manifests, recovery, say


def trust_artifacts(manifest, meta, source):
    """A bundle chooses the version, never the repository: that comes from this engine's manifest."""
    if not re.fullmatch(r"[\w.+:~-]{1,128}", meta["app_version"]):
        raise Failure(f"{source}: app_version {meta['app_version']!r} is not a version")
    if meta["artifacts"].keys() != manifest["components"].keys():
        raise Failure(f"{source}: its components are not those of this engine's manifest")
    for name, item in manifest["components"].items():
        given = meta["artifacts"][name]
        if item["type"] != "oci" or not isinstance(given, dict) or given.get("type") != "oci" \
                or given.get("image") != item["image"] \
                or not re.fullmatch(r"\w[\w.-]{0,127}", str(given.get("tag"))) \
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(given.get("digest"))):
            raise Failure(f"{source}: component {name} is not a pinned {item.get('image', 'package')} image")


def trust_mounts(manifest, meta, settings, source):
    """Where the bundle's host directories go: only to settings the manifest declares as paths, as {setting: path}."""
    declared, found = manifests.mounts(manifest, settings), {}
    for name in meta["mounts"]:
        if manifest.get("settings", {}).get(name, {}).get("type") != "path":
            raise Failure(f"{source} holds mounts/{name}, and {manifest['name']} has no host directory {name}")
        if name not in declared:
            raise Failure(f"{source} holds mounts/{name}, and {name} is not set in its settings.yml")
        found[name] = declared[name]
    return found


def map_paths(manifest, file, pairs):
    """Check a staged settings.yml, with each --map-path applied to its path settings. Returns the settings."""
    settings, given = manifests.settings(manifest, file), manifests.load_yaml(file)
    for pair in pairs:
        old, _, new = pair.partition("=")
        if not old.startswith("/") or not new.startswith("/"):
            raise Failure(f"--map-path {pair}: give two absolute paths as old=new")
        old, new, hits = old.rstrip("/"), new.rstrip("/"), 0
        for name, path in manifests.mounts(manifest, settings).items():
            if path == old or path.startswith(old + "/"):
                given[name] = new + path[len(old):]
                hits += 1
        if not hits:
            raise Failure(f"--map-path {pair}: no path in the bundle's settings starts with {old}")
    if pairs:
        file.write_text(yaml.safe_dump(given, allow_unicode=True))
    return manifests.settings(manifest, file)


def restore(inst, args):
    recovery.settle(inst, allow_failed=True)
    source = Path(args.bundle).absolute()
    if not source.is_file():
        raise Failure(f"{source}: no such bundle")
    manifest, _ = manifests.load(inst.engine, inst.app)
    checks.check_mount(inst)
    inst.begin("restore", "preflight")
    with recovery.guarded(inst):
        staging = inst.staging()
        inst.play("install", "packages")
        found = inst.play("restore", "unpack", labrack_role=str(manifests.find(inst.engine, inst.app).parent.parent),
                          labrack_staging=str(staging), labrack_bundle_path=str(source),
                          labrack_bundle_sha256="", labrack_dir=str(inst.dir))["restore"]
        meta = found["meta"]
        if not meta["app_version"]:
            raise Failure(f"{source} was made of an app that was not installed, so it names no version to deploy")
        trust_artifacts(manifest, meta, source)
        settings = map_paths(manifest, staging / "settings.yml", args.map_path)
        manifests.secrets(manifest, staging / "secrets.yml")
        mounts = trust_mounts(manifest, meta, settings, source)
        for path in mounts.values():
            if os.path.lexists(path) and not (os.path.isdir(path) and not os.listdir(path)):
                raise Failure(f"{path} is not empty; use --map-path {path}=<empty directory>")
        target = {"engine_release": inst.release, "app_version": meta["app_version"], "artifacts": meta["artifacts"]}
        inst.play("update", "pull", labrack_artifacts=target["artifacts"])
        if inst.holds_data() or inst.operation["prior_status"] in ("installed", "recovery_failed"):
            checks.check_space(inst, backup=bundle.tree_size(inst.data) if inst.data.is_dir() else 0)
            backups.automatic_backup(inst, "pre-restore")
        else:
            inst.stage("backing_up", stopped=inst.outside.docker.running(inst.project))
            containers.stop(inst.outside.docker, inst.project)
        inst.stage("applying", target=target, mounts=mounts)
        inst.play("restore", "place", labrack_dir=str(inst.dir), labrack_staging=str(staging),
                  labrack_old=str(inst.old()), labrack_mounts=mounts)
        inst.backups.mkdir(0o700, exist_ok=True)
        deployment.deploy(inst, target, inst.engine)
    say(f"{inst.label}: restored {source}; {instance.current(inst)}")
