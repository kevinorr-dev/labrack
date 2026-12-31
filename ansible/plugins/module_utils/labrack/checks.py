"""What has to be true of the disks and of an instance's files before an operation begins."""
import shutil

from . import Failure, manifest as manifests, paths


def check_space(inst, backup=0, images=0):
    """Fail unless the disks hold twice what the backup and the images need."""
    needs = {}
    for path, amount in ((inst.dir, backup), (paths.DOCKER, images)):
        while not path.exists():
            path = path.parent
        entry = needs.setdefault(path.stat().st_dev, [path, 0])
        entry[1] += 2 * amount
    for path, amount in needs.values():
        free = shutil.disk_usage(path).free
        if free < amount:
            raise Failure(f"{path} has {free >> 20} MiB free, and {(amount >> 20) + 1} MiB is needed")


def check_mount(inst):
    if inst.data.is_mount():
        raise Failure(f"{inst.data} is a mount point, so its contents can't be swapped in one step")


def check_restorable(inst):
    """Refuse settings or secrets that a restore would refuse in the bundle. Returns the app's host directories."""
    manifest, _ = manifests.load(inst.engine, inst.app)
    settings = manifests.settings(manifest, inst.dir / "settings.yml")
    if (inst.dir / "secrets.yml").exists():  # else the backup writes an empty one
        manifests.secrets(manifest, inst.dir / "secrets.yml")
    return manifests.mounts(manifest, settings)
