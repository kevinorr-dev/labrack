"""Which guests Labrack may touch, and what a new one is made of."""
import re

from . import Elsewhere, Failure

OWNED, FOREIGN = "_+labrack", "_+lab"
DEBIAN = 13
SIZE = {"cores": 2, "memory": 1024, "swap": 512}
DISK = 8  # GiB
NOTHING_CREATED = "nothing was created"


def tags_of(config):
    return [tag for tag in re.split(r"[;,\s]+", config.get("tags") or "") if tag]


def tags(app, instance):
    """The four lanes: who owns it, what it runs on, what kind of guest it is, and its app."""
    return ";".join((OWNED, "_-debian", "_-docker", "_-lxc", f"_{app}" + ("" if instance == "default"
                                                                          else f"--{instance}")))


def check_owned(vmid, config):
    """Refuse a guest that doesn't carry the exact tag, or that says it is homelab-infra's as well."""
    found = tags_of(config)
    if OWNED not in found or FOREIGN in found:
        raise Failure(f"guest {vmid} is not Labrack's: it needs the tag {OWNED}, without {FOREIGN}, and has "
                      f"{', '.join(found) or 'no tags'}. It was left alone")


def path(pve, vmid, rest):
    return f"/nodes/{pve.node()}/lxc/{vmid}/{rest}"


def owned(pve, vmid, node=None):
    """The configuration of a guest of Labrack's on this node. Raises Elsewhere when another node has it."""
    if vmid is None:
        raise Failure("name the guest with --vmid")
    row = next((row for row in pve.get("/cluster/resources", type="vm") if row.get("vmid") == vmid), None)
    if row is None:
        raise Failure(f"there is no guest {vmid}")
    if node and node != row["node"]:
        raise Failure(f"guest {vmid} is on {row['node']}, not on {node}")
    if row["type"] != "lxc":
        raise Failure(f"guest {vmid} is not Labrack's: it is a virtual machine. It was left alone")
    if row["node"] != pve.node():
        raise elsewhere(pve, row["node"])
    config = pve.get(path(pve, vmid, "config"))
    check_owned(vmid, config)
    return config


def elsewhere(pve, node):
    members = {item["name"]: item for item in pve.get("/cluster/status") if item["type"] == "node"}
    if node not in members:
        raise Failure(f"there is no node {node}; this cluster has {', '.join(sorted(members))}")
    if not members[node].get("online") or not members[node].get("ip"):
        raise Failure(f"node {node} is offline")
    return Elsewhere(node, members[node]["ip"])


def is_running(pve, vmid):
    return pve.get(path(pve, vmid, "status/current"))["status"] == "running"


def require_running(pve, vmid):
    if not is_running(pve, vmid):
        raise Failure(f"guest {vmid} is stopped; start it with `pct start {vmid}` and try again")


# A new guest

def choose_storage(pve, wanted):
    """The storage for its disk: the one asked for, or the only one that takes containers."""
    rows = pve.get(f"/nodes/{pve.node()}/storage", content="rootdir", enabled=1)
    active = sorted(row["storage"] for row in rows if row.get("active"))
    if wanted in active:
        return wanted
    choices = f"active storages for containers on {pve.node()}: {', '.join(active) or 'none'}"
    if wanted:
        raise Failure(f"storage {wanted} can't be used; {choices}; {NOTHING_CREATED}")
    if len(active) != 1:
        raise Failure(f"name a storage with --storage; {choices}; {NOTHING_CREATED}")
    return active[0]


def choose_vmid(pve, wanted):
    if wanted is None:
        return int(pve.get("/cluster/nextid"))
    for row in pve.get("/cluster/resources", type="vm"):
        if row.get("vmid") == wanted:
            raise Failure(f"VMID {wanted} is taken by {row.get('name') or 'another guest'} on {row['node']}, which was "
                          f"left alone; {NOTHING_CREATED}")
    return wanted


def choose_template(pve):
    """The newest Debian template that is cached here. Without one it is downloaded."""
    pattern = re.compile(rf"debian-{DEBIAN}-standard_([0-9][0-9.-]*)_{pve.architecture()}\.tar\.[a-z]+")

    def version(name):
        match = pattern.fullmatch(name)
        return match and [int(number) for number in re.findall(r"[0-9]+", match[1])]

    storages = [row["storage"] for row in pve.get(f"/nodes/{pve.node()}/storage", content="vztmpl", enabled=1)
                if row.get("active")]
    storages.sort(key=lambda name: (name != "local", name))
    if not storages:
        raise Failure(f"{pve.node()} has no active storage for container templates; {NOTHING_CREATED}")
    cached = [(version(volume["volid"].rpartition("/")[2]), -number, volume["volid"])
              for number, storage in enumerate(storages)
              for volume in pve.get(f"/nodes/{pve.node()}/storage/{storage}/content", content="vztmpl")
              if version(volume["volid"].rpartition("/")[2])]
    if cached:
        return max(cached)[2]
    for refreshed in (False, True):
        if refreshed:
            pve.refresh_templates()
        offered = [row["template"] for row in pve.get(f"/nodes/{pve.node()}/aplinfo") if version(row["template"])]
        if offered:
            name = max(offered, key=version)
            pve.download_template(storages[0], name)
            return f"{storages[0]}:vztmpl/{name}"
    raise Failure(f"Proxmox offers no Debian {DEBIAN} template for {pve.architecture()}; {NOTHING_CREATED}")


def options(app, instance, name, storage, bridge, vlan, ip):
    """What `pct create` gets. Docker in an unprivileged container needs nesting and keyctl."""
    ip, _, nameserver = ip.partition(",dns=")
    net = f"name=eth0,bridge={bridge},ip={ip}" + (f",tag={vlan}" if vlan else "")
    return {"hostname": name, "ostype": "debian", "unprivileged": 1, "features": "nesting=1,keyctl=1", "onboot": 1,
            "rootfs": f"{storage}:{DISK}", "net0": net, "tags": tags(app, instance), **SIZE,
            **({"nameserver": nameserver} if nameserver else {})}
