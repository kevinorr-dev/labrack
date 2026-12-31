"""proxmox.Proxmox without Proxmox: the nodes of a cluster, their storages and guests, and `rack` in each guest."""
import copy
import hashlib
import io
import itertools
import json
import tarfile

from node import Failure, up, worker

NEWEST = "v1.2.0"


class Guest:
    """`apps` is what `rack status` tells. `goes_wrong` maps a rack command to its exit code or to a function that is
    called instead, and None as an exit code cuts the unit off, as a reboot does."""

    def __init__(self, node, config, kind="lxc", running=True):
        self.node, self.config, self.kind, self.running = node, dict(config), kind, running
        self.files, self.apps, self.goes_wrong, self.ran = {}, {}, {}, []
        self.unit, self.number = None, itertools.count(1)
        self.status = None  # what `rack status --json` prints instead of the truth
        self.address = "192.0.2.10/24"

    def digest(self):
        return hashlib.sha1(json.dumps(self.config, sort_keys=True).encode()).hexdigest()

    def rack(self, words):
        """Do what a command of rack does to the guest, and give its exit code."""
        self.ran.append(" ".join(words))
        wrong = self.goes_wrong.pop(words[0], 0)
        if callable(wrong):
            wrong = wrong()
        name = tuple(words[words.index(flag) + 1] for flag in ("--app", "--instance")) if "--app" in words else None
        item = self.apps.get(name)
        if wrong is None:
            item["pending_operation"] = {"kind": words[0], "stage": "applying", "active": False}
        if wrong != 0:
            return wrong
        if words[0] == "install":
            item |= {"app_version": item["app_version"] or NEWEST, "status": "installed"}
        elif words[0] == "restore":
            item |= {"app_version": self.files[words[1]].decode(), "status": "installed"}
        elif words[0] == "recover":
            item["pending_operation"] = None
        elif words[0] == "backup":
            self.files[words[words.index("--output") + 1]] = item["app_version"].encode()
        elif words[0] == "remove" and "--purge-data" in words:
            del self.apps[name]
        elif words[0] == "remove":
            item["status"] = "removed"
        return 0


class Cluster:
    def __init__(self, *nodes):
        self.nodes = {name: f"192.0.2.{number}" for number, name in enumerate(nodes or ("one",), 1)}
        self.guests, self.calls = {}, []
        self.storages = {"tank": "rootdir,images", "local": "vztmpl,iso"}
        self.templates = ["local:vztmpl/debian-13-standard_13.1-1_amd64.tar.zst"]
        self.offered = ["debian-13-standard_13.2-1_amd64.tar.zst", "debian-12-standard_12.9-1_amd64.tar.zst"]
        self.before = {}  # {method: function that is called once, before the call of that name}

    def add(self, vmid, tags="_+labrack;_-debian;_-docker;_-lxc;_mailpit", node=None, version=NEWEST, **more):
        """A guest that has Mailpit, or no app when `version` is None."""
        guest = self.guests[vmid] = Guest(node or next(iter(self.nodes)), {"hostname": "mailpit", "tags": tags}, **more)
        if version:
            guest.apps["mailpit", "default"] = app(app_version=version)
        return guest

    def snapshot(self):
        """Everything that a refusal must leave as it was."""
        return copy.deepcopy({vmid: (guest.node, guest.config, guest.running, guest.files, guest.apps, guest.ran)
                              for vmid, guest in self.guests.items()})


def app(name="mailpit", instance="default", **more):
    return {"app": name, "instance": instance, "app_version": None, "status": "installed", "engine_release": "v0.1.0",
            "pending_operation": None, "ports": {"http": {"port": 8025, "scheme": "http"},
                                                 "smtp": {"port": 1025, "scheme": "smtp"}}, **more}


def unpack(archive, strip):
    """The files of a .tar.gz as {name: content}, as `tar --strip-components` names them."""
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        found = {"/".join(entry.name.split("/")[strip:]): tar.extractfile(entry).read() for entry in tar if entry.isfile()}
    return {name: content for name, content in found.items() if name}


class Proxmox:
    def __init__(self, cluster, name=None):
        self.cluster, self.name = cluster, name or next(iter(cluster.nodes))

    def _called(self, method, *what):
        self.cluster.calls.append(" ".join(map(str, (method, *what))))
        if act := self.cluster.before.pop(method, None):
            act()

    def _guest(self, vmid, running=False):
        guest = self.cluster.guests.get(vmid)
        if not guest or guest.node != self.name:
            raise Failure(f"Configuration file 'nodes/{self.name}/lxc/{vmid}.conf' does not exist")
        if running and not guest.running:
            raise Failure(f"container '{vmid}' not running!")
        return guest

    def node(self):
        return self.name

    def architecture(self):
        return "amd64"

    def get(self, path, **options):
        self._called("get", path)
        cluster, parts = self.cluster, path.strip("/").split("/")
        if path == "/cluster/resources":
            return [{"vmid": vmid, "node": guest.node, "type": guest.kind, "name": guest.config["hostname"]}
                    for vmid, guest in cluster.guests.items()]
        if path == "/cluster/status":
            return [{"type": "cluster", "name": "lab"}, *({"type": "node", "name": name, "ip": ip, "online": 1}
                                                          for name, ip in cluster.nodes.items())]
        if path == "/cluster/nextid":
            return str(next(vmid for vmid in itertools.count(100) if vmid not in cluster.guests))
        assert parts[:2] == ["nodes", self.name], path
        if parts[2:] == ["storage"]:
            return [{"storage": name, "active": 1} for name, content in cluster.storages.items()
                    if options["content"] in content.split(",")]
        if parts[2] == "storage":
            return [{"volid": volume} for volume in cluster.templates if volume.startswith(f"{parts[3]}:")]
        if parts[2] == "aplinfo":
            return [{"template": name} for name in cluster.offered]
        guest = self._guest(int(parts[3]))
        if parts[4] == "config":
            return {**guest.config, "digest": guest.digest()}
        if parts[4] == "status":
            return {"status": "running" if guest.running else "stopped"}
        return [{"name": "lo", "inet": "127.0.0.1/8"}, {"name": "eth0", "inet": guest.address}] if guest.running else []

    def set(self, path, description, digest):
        self._called("set", path)
        guest = self._guest(int(path.split("/")[4]))
        if digest != guest.digest():
            raise Failure("detected modified configuration - file changed by other user? Try again.")
        guest.config["description"] = description.rstrip("\n") + "\n"  # as Proxmox gives it back

    def refresh_templates(self):
        self._called("refresh_templates")

    def download_template(self, storage, template):
        self._called("download_template", storage, template)

    def create(self, vmid, template, **options):
        self._called("create", vmid)
        if vmid in self.cluster.guests:
            raise Failure(f"CT {vmid} already exists on node '{self.cluster.guests[vmid].node}'")
        self.cluster.guests[vmid] = Guest(self.name, options, running=False)

    def start(self, vmid):
        self._called("start", vmid)
        self._guest(vmid).running = True

    def stop(self, vmid):
        self._called("stop", vmid)
        self._guest(vmid).running = False

    def destroy(self, vmid):
        self._called("destroy", vmid)
        if self._guest(vmid).running:
            raise Failure(f"container {vmid} is running")
        del self.cluster.guests[vmid]

    def push(self, vmid, source, path, mode="0600"):
        self._called("push", vmid, path)
        with open(source, "rb") as file:
            guest = self._guest(vmid, running=True)
            guest.files[path] = file.read()
        if path.endswith("/state.json"):
            found = json.loads(guest.files[path])
            guest.apps[found["app"], found["instance"]] = app(found["app"], found["instance"], status=found["status"])

    def pull(self, vmid, path, target):
        self._called("pull", vmid, path)
        with open(target, "wb") as file:
            file.write(self._guest(vmid, running=True).files[path])

    def exec(self, vmid, command, limit=1 << 20, timeout=900):
        self._called("exec", vmid, command[0])
        code, output = self._run(self._guest(vmid, running=True), list(command))
        if len(output) > limit:
            raise Failure(f"guest {vmid}: {command[0]} printed more than {limit} bytes")
        return code, output, ""

    def _run(self, guest, command):
        if command[0] == "find":
            return guest.goes_wrong.get("find", 0), b"/opt/labrack\n" if guest.apps else b""
        if command[:2] == [worker.RACK, "status"]:
            if "status" in guest.goes_wrong:
                return guest.goes_wrong["status"], b""
            if not guest.apps and guest.status is None:
                return 127, b""
            lines = "".join(json.dumps(item) + "\n" for item in guest.apps.values()).encode()
            return 0, lines if guest.status is None else guest.status
        if command[0] == "systemd-run":
            if guest.unit and guest.unit["runs"]:
                return 1, b"Unit labrack-rack.service was already loaded or has a fragment file."
            words = command[command.index(worker.RACK) + 1:]
            record = next(word for word in command if "ExecStopPost" in word)
            guest.unit = {"id": f"{next(guest.number):032x}", "words": words, "runs": True,
                          # Installing Docker reloads systemd, which then writes a $$ of a transient unit as $$$$.
                          "records": "$$" not in record or words[0] not in ("install", "restore")}
        elif command[:3] == ["sh", "-c", worker.STATE]:
            unit = guest.unit or {"id": "", "words": [], "runs": False}
            return 0, (f"SubState={'running' if unit['runs'] else 'dead'}\nInvocationID={unit['id']}\n"
                       f"Description=rack {' '.join(unit['words'])}\n"
                       f"Outcome={guest.files.get(worker.OUTCOME, '')}\n"
                       f"Seen={guest.files.get(worker.SEEN, '')}\n").encode()
        elif command[-1] == worker.SEEN:
            guest.files[worker.SEEN] = command[-2]
        elif command[0] == "test":
            return int(command[-1] not in guest.files), b""
        elif command[0] == "sha256sum":
            return 0, f"{hashlib.sha256(guest.files[command[1]]).hexdigest()}  {command[1]}\n".encode()
        elif command[:3] == ["sh", "-c", up.ENGINE]:
            packed, _, strip = command[4:]
            if not {"bin/rack", "bin/rack-engine"} <= set(unpack(guest.files.pop(packed), int(strip))):
                return 1, b"chmod: cannot access bin/rack"
        elif command[0] == "rm" or "rm -f" in command[2]:
            guest.files.pop(command[-1], None)
        elif command[0] == "timeout":
            return 0, b"running\n"
        return 0, b""

    def relay(self, vmid, command, write):
        """Let the unit do its work, and watch it end."""
        self._called("relay", vmid)
        guest = self._guest(vmid, running=True)
        if command[0] == "env":
            write(f"checked {' '.join(command[1:])}\n")
            return 0
        if guest.unit and guest.unit["id"] == command[-1]:
            self.finish(guest, write)
        return 0

    @staticmethod
    def finish(guest, write=lambda _: None):
        unit = guest.unit
        if unit and unit["runs"]:
            code = guest.rack(unit["words"])
            unit["runs"] = False
            write(f"rack: {unit['words'][0]} ended\n")
            if code is not None and unit["records"]:
                guest.files[worker.OUTCOME] = f"{unit['id']} exited {code} rack {' '.join(unit['words'])}"
