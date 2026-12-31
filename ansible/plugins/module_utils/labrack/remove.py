"""`rack remove`: the containers, and the data only when asked."""
from . import recovery, say


def remove(inst, args):
    recovery.settle(inst, allow_failed=True)
    if inst.state is None:
        return  # what it recovered was the removal itself
    inst.begin("remove", "applying", purge=args.purge_data)
    try:
        with inst.recovery():  # it can only be finished, so its output is no reason to stop halfway
            done = recovery.finish_remove(inst)
    except Exception:
        if inst.dir.exists() and inst.operation and inst.operation["stage"] == "applying":
            inst.give_up()
        raise
    say(f"{inst.label}: {done}")
