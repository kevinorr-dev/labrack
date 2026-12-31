"""`rack` inside a guest, as one transient systemd unit, so that it goes on when nobody watches it.

The unit has one fixed name. systemd refuses to start it while it runs, so a guest never has two workers, and `labrack
resume` knows where to look. When it ends it writes down how, so any number of watchers, or none, can learn that.
"""
import time
from typing import NamedTuple, Optional

from . import Failure, Output, notes, say

UNIT = "labrack-rack.service"
RACK = "/usr/local/bin/rack"
DIRECTORY = "/var/lib/labrack"  # what labrack hands to rack and takes from it; only root reads it
OUTCOME = f"{DIRECTORY}/outcome"  # of the last unit: its invocation ID, how it exited and what it was
SEEN = f"{DIRECTORY}/seen"  # the invocation ID of the last outcome that a watcher has reported
BOOT_TIMEOUT = 120  # seconds
NONE, RUNNING, ENDED = "none", "running", "ended"
STATE = """systemctl show "$1" --property SubState,InvocationID,Description || exit 1
echo "Outcome=$(cat "$2" 2>/dev/null)"; echo "Seen=$(cat "$3" 2>/dev/null)\""""
# Print what a unit prints, from its start until it has ended. The state is read before the journal, so that nothing
# written before the end is missed. Ansible's modules also log to syslog, which isn't for the operator.
FOLLOW = """d=$(mktemp -d) && trap 'rm -rf "$d"' EXIT || exit 1
while :; do
  now=$(systemctl show "$1" --property SubState --value) || exit 1
  id=$(systemctl show "$1" --property InvocationID --value)
  journalctl --sync
  journalctl --quiet --output cat --cursor-file "$d/cursor" "_SYSTEMD_INVOCATION_ID=$2" _TRANSPORT=stdout || exit 1
  case $now in failed|dead) exit 0;; esac
  [ "$id" = "$2" ] || exit 0
  sleep 0.5
done"""
# systemd gives the outcome only in the environment. It leaves a $ inside a longer word to the shell. As $$ it would
# reach the shell as $$, its PID, once `systemctl daemon-reload` has run meanwhile, as an installation of Docker does.
RECORD = """/bin/sh -c 'umask 077; echo "$INVOCATION_ID $EXIT_CODE $EXIT_STATUS {what}" > {file}.new; """ \
         """mv {file}.new {file}'"""


class Unit(NamedTuple):
    phase: str
    id: str = ""
    code: Optional[int] = None
    what: str = ""


def state(pve, vmid, watched=None):
    """The unit that runs, or the outcome of the last one when nobody has reported it, or that of `watched`."""
    code, output, error = pve.exec(vmid, ["sh", "-c", STATE, "labrack", UNIT, OUTCOME, SEEN], limit=1 << 16)
    found = dict(line.partition("=")[::2] for line in output.decode(errors="replace").splitlines())
    if code or not found.get("SubState"):
        raise Failure(f"guest {vmid}: systemd did not answer: {error}")
    running = found["SubState"] not in ("dead", "failed")
    if running and watched in (None, found["InvocationID"]):
        return Unit(RUNNING, found["InvocationID"], None, found["Description"])
    ended, _, how = found["Outcome"].partition(" ")
    if not ended or (ended != watched if watched else ended == found["Seen"]):
        return Unit(NONE)
    how, _, what = how.partition(" ")
    status, _, what = what.partition(" ")
    return Unit(ENDED, ended, int(status) if how == "exited" and status.isdigit() else 1, what)


def wait_until_booted(pve, vmid):
    """After a start: what is recovered needs Docker, which comes up with the rest of the guest."""
    deadline = time.monotonic() + BOOT_TIMEOUT
    while time.monotonic() < deadline:
        # It says "running" or "degraded" at the end of the boot, and "offline" before systemd answers.
        output = pve.exec(vmid, ["timeout", "60", "systemctl", "is-system-running", "--wait"], limit=4096)[1]
        if output.strip() in (b"running", b"degraded"):
            return
        time.sleep(1)
    raise Failure(f"guest {vmid} did not finish starting in {BOOT_TIMEOUT} seconds")


def require_idle(pve, vmid):
    if state(pve, vmid).phase == RUNNING:
        raise Failure(f"guest {vmid} is still busy; follow it with `labrack resume --vmid {vmid}`")


def start(pve, vmid, arguments, environ):
    require_idle(pve, vmid)
    what = f"rack {' '.join(arguments)}"
    # A failed unit would keep the name. This says nothing to one that runs, should another labrack be quicker.
    pve.exec(vmid, ["systemctl", "reset-failed", UNIT])
    # On a shutdown only rack is told to stop. It ends what it started, and has time to undo an operation.
    code, output, error = pve.exec(vmid, [
        "systemd-run", "--quiet", f"--unit={UNIT}", f"--description={what}", "--service-type=exec",
        "--property=KillMode=mixed", "--property=TimeoutStopSec=150",
        f"--property=ExecStopPost={RECORD.format(what=what, file=OUTCOME)}",
        "--setenv=HOME=/root", "--setenv=LANG=C.UTF-8",
        *(f"--setenv={name}={value}" for name, value in environ.items()), RACK, *arguments])
    if code:
        raise Failure(f"guest {vmid}: rack could not be started: {error or output.decode(errors='replace').strip()}")


def follow(pve, vmid, unit):
    """Print what a unit prints until it ends. Returns its exit code."""
    again = f"`labrack resume --vmid {vmid}`"
    for _ in range(5):
        try:
            pve.relay(vmid, ["sh", "-c", FOLLOW, "labrack", UNIT, unit.id], Output.write)
        except Failure:  # a signal
            raise Failure(f"stopped watching; rack goes on in guest {vmid}. Follow it with {again}") from None
        try:
            now = state(pve, vmid, unit.id)
        except Failure as error:
            raise Failure(f"guest {vmid} stopped answering ({error}); when it is up again, run {again}") from None
        if now.phase == ENDED:
            pve.exec(vmid, ["sh", "-c", 'echo "$1" > "$2"', "labrack", unit.id, SEEN])
            return now.code
        if now.phase == NONE:
            raise Failure(f"rack was cut off in guest {vmid}; run {again}")
    raise Failure(f"guest {vmid}: the journal can't be read; run {again}")


def run(pve, vmid, arguments, environ):
    start(pve, vmid, arguments, environ)
    return watch(pve, vmid)


def watch(pve, vmid):
    """Follow what was just started, which may have ended already. Returns its exit code."""
    unit = state(pve, vmid)
    if unit.phase == NONE:
        raise Failure(f"rack was cut off in guest {vmid}; run `labrack resume --vmid {vmid}`")
    return follow(pve, vmid, unit)


def statuses(pve, vmid, environ=None):
    """What `rack status --json` says of every instance, checked. With `environ`, rack may first be made ready."""
    for ready in (environ is None, True):
        code, output, error = pve.exec(vmid, [RACK, "status", "--json"], limit=notes.LIMIT, timeout=120)
        if code == 0:
            return notes.parse(output)
        if code == 127:
            # A missing rack can mean a broken installation. Only a guest without its
            # installation directory can be treated as never set up.
            probe, path, detail = pve.exec(vmid, ["find", "/opt", "-maxdepth", "1", "-name", "labrack"])
            if probe == 0 and not path:
                return []
            error = detail or error or "rack status exited 127"
            break
        if ready:
            break
        if run(pve, vmid, ["prepare"], environ):
            break
    raise Failure(f"guest {vmid}: rack could not say what it runs: {error}")


def choose(found, vmid, app, instance):
    """The one instance that a command is about, by the same rule as `rack`."""
    chosen = [item for item in found if app in (None, item["app"]) and instance in (None, item["instance"])]
    names = ", ".join(f"{item['app']}/{item['instance']}" for item in found) or "none"
    if len(chosen) != 1:
        raise Failure(f"guest {vmid}: " + ("name one instance with the app and --instance" if chosen else
                                           "has no such app instance") + f"; it has {names}")
    return chosen[0]


def about(item):
    return ["--app", item["app"], "--instance", item["instance"]]


def refresh_notes(pve, vmid):
    """Notes only describe the guest, so a problem with them is a warning."""
    try:
        notes.refresh(pve, vmid, statuses(pve, vmid))
    except Failure as error:
        say(f"warning: the Proxmox Notes of guest {vmid} were not updated: {error}")
