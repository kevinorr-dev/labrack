"""`labrack resume`: watch what runs in a guest, or bring what was cut off to an end."""
from . import Failure, guests, say, up, worker


def resume(args, node):
    pve, vmid = node.pve, args.vmid
    guests.owned(pve, vmid, args.node)
    if not guests.is_running(pve, vmid):
        say(f"guest {vmid} is stopped; starting it")
        pve.start(vmid)
        up.wait_for_address(pve, vmid)
    worker.wait_until_booted(pve, vmid)
    unit, code = worker.state(pve, vmid), None
    if unit.phase == worker.RUNNING:
        say(f"guest {vmid}: following `{unit.what}`, which is still running")
        code = worker.follow(pve, vmid, unit)
        if code:
            raise Failure(f"guest {vmid}: `{unit.what}` failed with exit code {code}")
    elif unit.phase == worker.ENDED:
        say(f"guest {vmid}: `{unit.what}` ended while nobody watched:")
        code = worker.follow(pve, vmid, unit)
    did = settle(args, node)
    worker.refresh_notes(pve, vmid)
    if code and not did:
        raise Failure(f"guest {vmid}: `{unit.what}` failed with exit code {code}; nothing is left to recover")
    say(f"guest {vmid}: " + ("done" if did or code is not None else "nothing was left to resume"))
    return {}


def settle(args, node):
    """Recover what is pending, then finish an installation that never got to its end. Returns whether it did either."""
    pve, vmid, did = node.pve, args.vmid, False
    found = worker.statuses(pve, vmid, node.mirrors)
    if not found:
        raise Failure(f"guest {vmid} was never set up; run `labrack remove --vmid {vmid} --destroy-guest`, and then "
                      "`labrack up` again")
    if args.app or args.instance:
        found = [worker.choose(found, vmid, args.app, args.instance)]
    for item in found:
        label, operation = f"{item['app']}/{item['instance']}", item.get("pending_operation")
        if operation:
            if operation.get("active"):
                raise Failure(f"guest {vmid}: someone runs rack by hand on {label}; wait until it has ended")
            say(f"guest {vmid}: recovering {label}")
            if worker.run(pve, vmid, ["recover", *worker.about(item)], node.mirrors):
                raise Failure(f"guest {vmid}: {label} could not be recovered")
            did = True
            item = next((now for now in worker.statuses(pve, vmid)
                         if worker.about(now) == worker.about(item)), {"status": "removed"})
        if item.get("status") == "new" and not item.get("app_version"):
            say(f"guest {vmid}: {label} is not installed yet; installing it")
            command = up.first_command(pve, vmid, item["app"], item["instance"])
            up.finish(node, vmid, worker.run(pve, vmid, command, node.mirrors))
            did = True
    return did
