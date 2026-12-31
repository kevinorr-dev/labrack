"""containers.Docker without Docker: the containers of a guest, each a Mailpit that keeps its messages in its volume.

Like a real upgrade, a version moves the database's schema forward when it starts, and an older version can't open a
newer one: a rollback that doesn't put the data back doesn't work.
"""
import json
import re
from pathlib import Path

from labrack import Failure


class Killed(BaseException):
    """Ends rack as a kill would: nothing in it tidies up."""


class Docker:
    def __init__(self, stage=lambda: None):
        """`stage` gives the stage of the operation in progress, for faults that belong to one."""
        self.stage = stage
        self.works = True  # not while its package is only half installed, though `docker` is there
        self.containers, self.images, self.registry, self.calls = {}, [], [], []
        self.broken = []  # tags whose health check fails, each alone or with a restart policy: "v1.0.0 unless-stopped"
        # What goes wrong: {"match": <regex on a call>, "do": <function that raises>}, optionally with a "stage"
        self.faults = []

    def called(self, text):
        self.calls.append(text)
        if not self.works:
            raise Failure("Cannot connect to the Docker daemon")
        for fault in list(self.faults):
            if re.search(fault["match"], text) and fault.get("stage") in (None, self.stage()):
                fault["do"](f"forced failure of: {text}")

    # What the engine calls

    def is_installed(self):
        return True

    def running(self, project):
        self.called(f"ps {project}")
        return sorted(name for name, c in self.containers.items() if c["project"] == project and c["running"])

    def stop(self, names):
        self.called(f"stop {' '.join(names)}")
        for name in names:
            self.containers[name] |= {"running": False, "wanted": False}

    def start(self, names):
        self.called(f"start {' '.join(names)}")
        for name in names:
            self._start(self.containers[name])

    # What the playbooks do with it

    def pull(self, reference):
        self.called(f"pull {reference}")
        if reference not in self.registry:
            raise Failure(f"manifest for {reference} not found")
        if reference not in self.images:
            self.images.append(reference)

    def up(self, project, services, start):
        """Make the project's containers those of a Compose file, and start them or leave them stopped."""
        self.called(f"up {project}" + ("" if start else " --no-start"))
        for service, spec in services.items():
            name = f"{project}-{service}-1"
            if spec["image"] not in self.images:
                raise Failure(f"{spec['image']} is not in the local images")
            for volume in spec["volumes"]:
                if not Path(volume["source"]).exists():
                    raise Failure(f"bind source path does not exist: {volume['source']}")
            if self.containers.get(name, {}).get("spec") != spec:
                self.containers[name] = {
                    "project": project, "spec": spec, "image": spec["image"], "restart": spec["restart"],
                    "environment": spec["environment"], "ports": [port.split(":")[0] for port in spec["ports"]],
                    "volumes": {volume["target"]: volume["source"] for volume in spec["volumes"]},
                    "running": False, "wanted": False}
            if start:
                self._start(self.containers[name])

    def remove(self, project):
        self.called(f"rm {project}")
        self.containers = {name: c for name, c in self.containers.items() if c["project"] != project}

    # What a test sees and does

    def reboot(self):
        for container in self.containers.values():
            container["running"] = False
        for container in self.containers.values():
            if container["restart"] == "unless-stopped" and container["wanted"]:
                self._start(container)

    def healthy(self, project):
        """Whether the project's app answers, and answers well."""
        return all(c["running"] and not {tag(c), f"{tag(c)} {c['restart']}"} & set(self.broken)
                   for c in self.containers.values() if c["project"] == project)

    def _start(self, container):
        container["wanted"] = True
        if container["running"]:
            return
        for other in self.containers.values():
            if other["running"] and set(other["ports"]) & set(container["ports"]):
                raise Failure("Bind for 0.0.0.0 failed: port is already allocated")
        path, schema = database(container), [int(part) for part in tag(container)[1:].split(".")]
        found = json.loads(path.read_text()) if path.exists() else {"messages": []}
        if found.get("schema", schema) <= schema:  # else it ends at once, as it can't read its database
            path.write_text(json.dumps(found | {"schema": schema}))
            container["running"] = True


def tag(container):
    return re.search(r":(v[0-9.]+)@", container["image"])[1]


def database(container):
    """Where a container's database is on this machine."""
    target, _, name = container["environment"]["MP_DATABASE"].rpartition("/")
    return Path(container["volumes"][target]) / name
