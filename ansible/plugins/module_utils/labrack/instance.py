"""One app instance: its directory, its state and its playbook runs."""
import contextlib
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from . import Failure, HandOver, engines, interrupts, manifest as manifests, paths, place, say, state

KEEP_LOGS = 30


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def described(version, artifacts):
    """A version, and what tells two builds of it apart."""
    pins = [item.get("digest") or item.get("sha256") for item in (artifacts or {}).values()]
    return f"{version} ({', '.join(pin.removeprefix('sha256:')[:12] for pin in pins)})"


def current(inst):
    """Which version an instance is on, for the end of a message."""
    if inst.operation:
        return (f"the {inst.operation['kind']} whose recovery failed before still has to be recovered: "
                "run `rack recover`")
    if inst.state.get("app_version") and inst.state.get("status") == "installed":
        return f"the app is on {described(inst.state['app_version'], inst.state['artifacts'])}"
    return "the app is not installed"


def hand_over(inst, release):
    """Leave a command to the engine that the instance belongs to."""
    other = paths.ENGINES / release / "bin/rack-engine"
    if not other.is_file():
        raise Failure(f"{inst.label} belongs to engine {release}, which is not installed")
    raise HandOver(other)


@contextlib.contextmanager
def warned(what):
    """Make a failure a warning, for tidying up after an operation that has succeeded."""
    try:
        yield
    except (Failure, OSError) as error:
        say(f"warning: {what}: {error}")


class Instance:
    """See the module. `engine` is the directory of the engine that acts on it, and `outside` what that reaches."""

    def __init__(self, app, name, engine, outside):
        for value in (app, name):
            if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", value):
                raise Failure(f"{value!r} is not a name: use lowercase letters, digits and single hyphens")
        self.engine, self.release, self.outside = engine, engine.name, outside
        self.app, self.name, self.label = app, name, f"{app}/{name}"
        self.dir = paths.APPS / app / name
        self.data, self.backups = self.dir / "data", self.dir / "backups"
        self.logs = paths.LOGS / app / name
        self.project = f"labrack-{app}-{name}"
        # state is what this process goes by, and known is what it last saw in state.json. Only save() changes either,
        # so they differ only when a write failed after it had reached the disk.
        self.state = self.known = state.read(self.dir / "state.json")
        self.log = None
        self.recovering = False

    @property
    def operation(self):
        return (self.state or {}).get("pending_operation")

    def save(self, new):
        """Replace state.json, unless another rack has changed it since this one last saw it."""
        with state.locked(paths.APPS):
            self.check_unchanged()
            self.write(new)

    def check_unchanged(self):
        """Under the lock: refuse to go on from a state that is no longer true."""
        if state.read(self.dir / "state.json") != self.known:
            raise Failure(f"{self.label}: another rack changed it in the meantime; look at `rack status` and try again")

    def write(self, new):
        try:
            state.write(self.dir / "state.json", new)
        finally:
            self.known = state.read(self.dir / "state.json")
        self.state = self.known

    def is_installed(self):
        return bool(self.state and self.state.get("app_version") and self.state.get("status") == "installed")

    def holds_data(self):
        return self.data.is_dir() and any(self.data.iterdir())

    # Operations

    def begin(self, kind, stage, **fields):
        """Claim the instance: record a new operation, owned by this process, before it changes anything."""
        new = self.state or {"schema_version": state.SCHEMA, "engine_release": self.release}
        prior = new.get("status") or "new"
        if self.operation:  # a failed recovery, which stays to be done unless this operation succeeds
            fields["failed_before"] = self.operation
        operation = {
            "id": secrets.token_hex(8), "kind": kind, "stage": stage, "started_at": state.now(), "owner": state.owner(),
            "prior_status": prior, **fields}
        paths.APPS.mkdir(parents=True, exist_ok=True)
        with state.locked(paths.APPS):
            self.check_unchanged()
            engines.require(self.engine)
            operation["created_instance"] = not self.dir.exists()
            self.dir.mkdir(0o700, parents=True, exist_ok=True)
            try:
                self.write({**new, "app": self.app, "instance": self.name, "pending_operation": operation})
            except BaseException:
                if operation["created_instance"] and not self.known:
                    place.remove(self.dir)
                raise

    def take_over(self):
        """Claim an operation that another process left, so that only one rack undoes it.

        What this process owns needs no claim: nobody else touches it while this process runs, and a full disk may
        refuse to write one.
        """
        if self.operation.get("owner") == state.owner():
            return
        claimed = {**self.state, "pending_operation": {**self.operation, "owner": state.owner()}}
        with state.locked(paths.APPS):
            self.check_unchanged()
            try:
                self.write(claimed)
            except OSError:
                # The unfinished bundle may be what fills the disk. Nothing needs it any more, and until the lock is
                # free nobody else can claim the operation.
                if not self.operation.get("part"):
                    raise
                state.kill_orphans(self.operation["id"])
                Path(self.operation["part"]).unlink(missing_ok=True)
                self.write(claimed)

    def mark(self, status=None, **fields):
        """Change what the operation says about itself."""
        self.save({**self.state, **({"status": status} if status else {}),
                   "pending_operation": {**self.operation, **fields}})

    def stage(self, name, **fields):
        self.mark(stage=name, **fields)
        say(f"{self.label}: {self.operation['kind']}: {name}")

    def finish(self, **fields):
        """End the operation: its results and the end of pending_operation reach the disk together."""
        new = {**self.state, **fields}
        new.pop("pending_operation", None)
        with interrupts.uninterrupted():
            self.save(new)
        self.clean()

    def give_up(self):
        """End the operation as if it had never begun. A failed recovery that it was to replace is there again."""
        operation = self.operation
        if not operation.get("failed_before"):
            self.finish(status=operation["prior_status"])
            return
        with interrupts.uninterrupted():
            self.save({**self.state, "status": operation["prior_status"],
                       "pending_operation": operation["failed_before"]})
        self.clean()

    @contextlib.contextmanager
    def unfinished(self):
        """Hold off every claim, and give the operations whose files are needed: one, and the failed ones before it.

        By the time an operation tidies up it has ended, so another rack may have begun the next one. Only state.json
        tells, not what this process remembers.
        """
        with state.locked(paths.APPS):
            found, operation = [], (state.read(self.dir / "state.json") or {}).get("pending_operation")
            while operation:
                found.append(operation)
                operation = operation.get("failed_before")
            yield found

    def delete(self):
        """Delete the instance, state.json last, so that a deletion that is cut off can be finished."""
        with state.locked(paths.APPS):  # an earlier operation may still be about to clean()
            self.check_unchanged()
            for path in self.dir.iterdir():
                if path.name != "state.json":
                    place.remove(path)
            (self.dir / "state.json").unlink()
            for directory in (self.dir, self.dir.parent):
                with contextlib.suppress(OSError):
                    directory.rmdir()
        self.state = self.known = None

    def clean(self):
        """Remove what operations worked with. It comes after the end of one, so a problem here can't fail it."""
        with warned("temporary files were not removed"), self.unfinished() as unfinished:
            needed = [operation["id"] for operation in unfinished]
            for path in self.dir.iterdir() if self.dir.exists() else ():  # the next operation may have deleted it
                match = re.fullmatch(r"\.(?:staging|old)-([0-9a-f]{16})", path.name)
                if match and match[1] not in needed:
                    place.remove(path)

    def staging(self):
        return self.dir / f".staging-{self.operation['id']}"

    def old(self):
        return self.dir / f".old-{self.operation['id']}"

    # Playbooks

    def variables(self, engine, version=None, artifacts=None, source=None):
        """What a deploying playbook gets, with the settings and secrets in source checked. See ansible/README.md."""
        manifest, role = manifests.load(engine, self.app)
        settings = manifests.settings(manifest, (source or self.dir) / "settings.yml")
        manifests.secrets(manifest, (source or self.dir) / "secrets.yml")
        ports = {name: settings[port["setting"]] for name, port in manifest["ports"].items()}
        health = manifest["health"]
        url = f"{manifest['ports'][health['port']]['scheme']}://127.0.0.1:{ports[health['port']]}{health['path']}"
        return {
            "labrack_app": self.app, "labrack_instance": self.name, "labrack_project": self.project,
            "labrack_dir": str(self.dir), "labrack_role": str(role), "labrack_tasks": str(engine / "ansible/tasks"),
            "labrack_version": version, "labrack_artifacts": artifacts or {}, "labrack_settings": settings,
            "labrack_ports": ports, "labrack_volumes": manifest["volumes"],
            "labrack_health": {"url": url, "timeout": health["timeout"]}}

    def play(self, playbook, step, engine=None, log=True, **variables):
        """Run a playbook to its end and return its custom stats, or raise Failure with its first failure."""
        names = {"labrack_app": self.app, "labrack_instance": self.name, "labrack_step": step}
        code, result, output = self.outside.ansible.run(
            engine or self.engine, playbook, names | variables, log=self.log_file() if log else None,
            operation=self.operation and self.operation["id"], relayed=self.recovering)
        if result is None:
            detail = f"see {self.log}" if log else output[-1000:]
            raise Failure(f"ansible-playbook {playbook}.yml ended with exit {code}: {detail}")
        if code or result["failures"]:
            raise Failure("; ".join(result["failures"]) or f"{playbook}.yml ended with exit {code}")
        return result["stats"]

    @contextlib.contextmanager
    def recovery(self):
        """Let playbooks run to their end even when nobody can read what they print."""
        self.recovering = True
        try:
            yield
        finally:
            self.recovering = False

    def log_file(self):
        if not self.log:
            self.logs.mkdir(0o700, parents=True, exist_ok=True)
            self.log = self.logs / f"{timestamp()}-{(self.operation or {}).get('kind', 'run')}.log"
            for old in sorted(self.logs.glob("*.log"))[:-KEEP_LOGS]:
                old.unlink()
        return self.log
