"""`labrack backup` on the node: rack writes a bundle in the guest, and it is pulled to this node's directory."""
import re

from . import Failure, guests, remove, say, worker

BUNDLE = "bundle.tar.zst"
IN_GUEST = f"{worker.DIRECTORY}/backup.tar.zst"


def backup(args, node):
    """Leaves BUNDLE in the work directory, and returns the digest that it had in the guest.

    With `final`, it is the backup before a removal, so what would refuse the removal refuses this already, and an app
    that was never installed has none.
    """
    pve, vmid = node.pve, args.vmid
    guests.owned(pve, vmid, args.node)
    guests.require_running(pve, vmid)
    worker.require_idle(pve, vmid)
    found = worker.statuses(pve, vmid, node.mirrors)
    if args.final:
        if not found and args.destroy_guest:
            return {"sha256": None}
        item = remove.chosen(args, found)
        if not item.get("app_version"):
            say(f"{item['app']}/{item['instance']} was never installed, so there is nothing to back up")
            return {"sha256": None}
    else:
        item = worker.choose(found, vmid, args.app, args.instance)
    guest = ["sh", "-c", 'umask 077; mkdir -p "$1" && rm -f "$2"', "labrack", worker.DIRECTORY, IN_GUEST]
    if pve.exec(vmid, guest)[0]:
        raise Failure(f"guest {vmid}: {worker.DIRECTORY} can't be written")
    if code := worker.run(pve, vmid, ["backup", *worker.about(item), "--output", IN_GUEST], node.mirrors):
        raise Failure(f"guest {vmid}: rack backup failed with exit code {code}")
    try:
        code, output, error = pve.exec(vmid, ["sha256sum", IN_GUEST], limit=4096)
        match = re.match(rb"([0-9a-f]{64}) ", output)
        if code or not match:
            raise Failure(f"guest {vmid}: the backup can't be read: {error}")
        pve.pull(vmid, IN_GUEST, node.work / BUNDLE)
    finally:
        pve.exec(vmid, ["rm", "-f", IN_GUEST])
    return {"sha256": match[1].decode(), "app": item["app"], "instance": item["instance"]}
