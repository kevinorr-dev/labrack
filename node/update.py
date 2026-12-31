"""`labrack update`: `rack update` in the guest, with its flags."""
from . import Failure, Output, guests, worker

FLAGS = ("app_only", "engine_only")


def update(args, node):
    pve, vmid = node.pve, args.vmid
    guests.owned(pve, vmid, args.node)
    guests.require_running(pve, vmid)
    worker.require_idle(pve, vmid)
    item = worker.choose(worker.statuses(pve, vmid, None if args.check else node.mirrors), vmid, args.app,
                         args.instance)
    command = ["update", *worker.about(item), *(f"--{flag.replace('_', '-')}" for flag in FLAGS if getattr(args, flag))]
    if args.check:  # it changes nothing, so it can be cut off
        environ = [f"{name}={value}" for name, value in node.mirrors.items()]
        code = pve.relay(vmid, ["env", *environ, worker.RACK, *command, "--check"], Output.write)
    else:
        code = worker.run(pve, vmid, command, node.mirrors)
        worker.refresh_notes(pve, vmid)
    if code:
        raise Failure(f"guest {vmid}: rack update failed with exit code {code}")
    return {}
