"""`labrack up`: a new guest with an app. Until rack starts in it, a failure removes the guest again."""
import ipaddress
import json
import time

from . import Failure, guests, interrupts, notes, say, worker

ADDRESS_TIMEOUT = 90  # seconds, for DHCP
RESTORE = f"{worker.DIRECTORY}/restore.tar.zst"  # the bundle an unfinished `up --restore` still has to restore
ENGINE = """set -e
umask 022
s=/opt/labrack/engine/.staging-labrack
rm -rf "$s" && mkdir -p "$s"
tar -xzf "$1" -C "$s" --no-same-owner --strip-components="$3"
chmod 755 "$s" "$s/bin/rack" "$s/bin/rack-engine"
rm -rf "/opt/labrack/engine/$2" && mv "$s" "/opt/labrack/engine/$2"
install -m 755 "/opt/labrack/engine/$2/bin/rack" /usr/local/bin/rack
rm -f "$1\""""


def up(args, node):
    pve, instance = node.pve, args.instance or "default"
    node.archive.check_app(args.app)
    if args.node and args.node != pve.node():
        raise guests.elsewhere(pve, args.node)
    storage = guests.choose_storage(pve, args.storage)
    vmid = guests.choose_vmid(pve, args.vmid)
    template = guests.choose_template(pve)
    name = args.name or args.app + ("" if instance == "default" else f"-{instance}")
    options = guests.options(args.app, instance, name, storage, args.bridge, args.vlan, args.ip)
    vmid = create(pve, vmid, args.vmid is not None, template, options)
    try:
        say(f"guest {vmid} ({name}) created on {pve.node()}, on storage {storage}")
        pve.start(vmid)
        say(f"guest {vmid} has address {wait_for_address(pve, vmid)}")
        stage(node, vmid, args.app, instance, args.restore)
        worker.start(pve, vmid, first_command(pve, vmid, args.app, instance), node.mirrors)
    except BaseException as error:
        with interrupts.deferred():
            say(f"guest {vmid} was not finished ({error or type(error).__name__}); removing it again")
            destroy(pve, vmid)
        raise
    finish(node, vmid, worker.watch(pve, vmid))
    return {"vmid": vmid}


def create(pve, vmid, chosen, template, options):
    """Create the guest. Proxmox refuses a VMID that something else took meanwhile, and then the next free one is it."""
    for _ in range(5):
        with interrupts.deferred():
            try:
                pve.create(vmid, template, **options)
                return vmid
            except Failure as error:
                taken = any(row.get("vmid") == vmid for row in pve.get("/cluster/resources", type="vm"))
                if chosen or not taken:
                    raise Failure(f"the guest could not be created: {error}") from None
        vmid = guests.choose_vmid(pve, None)
    raise Failure("other guests kept taking the next free VMID; try again, or name one with --vmid")


def destroy(pve, vmid):
    """Destroy a guest of Labrack's, whose tag is read again just before."""
    with interrupts.deferred():
        guests.check_owned(vmid, pve.get(guests.path(pve, vmid, "config")))
        if guests.is_running(pve, vmid):
            pve.stop(vmid)
        pve.destroy(vmid)


def wait_for_address(pve, vmid):
    deadline = time.monotonic() + ADDRESS_TIMEOUT
    while time.monotonic() < deadline:
        address = notes.address_of(pve, vmid)
        if address and not ipaddress.ip_address(address).is_link_local:
            return address
        time.sleep(0.5)
    raise Failure(f"guest {vmid} got no IPv4 address in {ADDRESS_TIMEOUT} seconds; check --bridge, --vlan and --ip")


def stage(node, vmid, app, instance, restore):
    """Put the engine and a new instance's files into the guest. state.json is last: with it, `resume` can go on."""
    pve, release = node.pve, node.archive.release
    where = f"/opt/labrack/apps/{app}/{instance}"
    in_guest(pve, vmid, ["mkdir", "-p", "-m", "700", worker.DIRECTORY])
    if restore:
        pve.push(vmid, restore, RESTORE)
    packed = f"{worker.DIRECTORY}/engine.tar.gz"
    pve.push(vmid, node.archive.file, packed)
    in_guest(pve, vmid, ["sh", "-c", ENGINE, "labrack", packed, release, str(node.archive.strip)])
    in_guest(pve, vmid, ["sh", "-c", 'umask 022; mkdir -p "$1" && chmod 700 "$1"', "labrack", where])
    state = {"schema_version": 1, "app": app, "instance": instance, "engine_release": release, "status": "new"}
    for name, text in (("settings.yml", "# This instance's settings. The app's README lists them.\n{}\n"),
                       ("state.json", json.dumps(state, indent=2) + "\n")):
        file = node.work / name
        file.write_text(text)
        pve.push(vmid, file, f"{where}/{name}")


def in_guest(pve, vmid, command):
    code, output, error = pve.exec(vmid, command)
    if code:
        raise Failure(f"guest {vmid}: {command[0]} failed: {error or output.decode(errors='replace').strip()}")


def first_command(pve, vmid, app, instance):
    """What a new instance still needs: its bundle restored when it was given one, else an install."""
    about = ["--app", app, "--instance", instance]
    waiting = pve.exec(vmid, ["test", "-e", RESTORE])[0] == 0
    return ["restore", RESTORE, *about] if waiting else ["install", *about]


def finish(node, vmid, code):
    """The end of a new instance's first command."""
    if code:
        raise Failure(f"the app could not be installed in guest {vmid}, which was kept. Correct the cause and run "
                      f"`labrack resume --vmid {vmid}`, or give up with `labrack remove --vmid {vmid} --destroy-guest`")
    in_guest(node.pve, vmid, ["rm", "-f", RESTORE])
    worker.refresh_notes(node.pve, vmid)
    say(f"guest {vmid} is ready at {notes.address_of(node.pve, vmid)}")
