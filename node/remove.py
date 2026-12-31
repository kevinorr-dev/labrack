"""`labrack remove` on the node. The caller starts it only when it has the final backup, or was told to do without."""
from . import Failure, guests, say, up, worker


def chosen(args, found):
    """The instance to remove. A guest that holds another one, even a removed one with its data, isn't destroyed."""
    item = worker.choose(found, args.vmid, args.app, args.instance)
    others = [f"{other['app']}/{other['instance']}" for other in found if other is not item]
    if args.destroy_guest and others:
        raise Failure(f"guest {args.vmid} also holds {', '.join(others)}, so nothing was removed")
    return item


def remove(args, node):
    pve, vmid = node.pve, args.vmid
    guests.owned(pve, vmid, args.node)
    guests.require_running(pve, vmid)
    worker.require_idle(pve, vmid)
    found = worker.statuses(pve, vmid, node.mirrors)
    if found or not args.destroy_guest:
        item = chosen(args, found)
        command = ["remove", *worker.about(item), *(["--purge-data"] if args.purge_data else [])]
        if code := worker.run(pve, vmid, command, node.mirrors):
            raise Failure(f"guest {vmid}: rack remove failed with exit code {code}; the guest was kept")
    if not args.destroy_guest:
        worker.refresh_notes(pve, vmid)
        return {}
    left = [other for other in worker.statuses(pve, vmid)
            if not found or worker.about(other) != worker.about(item)]
    if left:
        raise Failure(f"guest {vmid} got another app instance meanwhile; it was kept")
    up.destroy(pve, vmid)
    say(f"guest {vmid} is destroyed")
    return {}
