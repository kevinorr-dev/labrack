"""playbooks.Ansible without Ansible: each playbook's steps, by the functions that its modules call.

It has to do what ansible/playbooks/ does, in the same order. gate/integration/test-playbooks.py runs the real ones.
"""
import json
import os
import zlib
from pathlib import Path

import yaml
from labrack import Failure, bundle, place, resolve, runtime
from labrack.playbooks import Run

from fake import compose, files


class Ansible:
    def __init__(self, docker, web, zstd):
        self.docker, self.web, self.zstd = docker, web, zstd
        self.runs = []  # each run's playbook and step
        self.before, self.after = {}, {}  # by step: what a test does right before one, or right after

    def ensure(self, engine):
        ready = runtime.path(engine) / "ready"
        ready.parent.mkdir(parents=True, exist_ok=True)
        ready.touch()

    def run(self, engine, playbook, variables, log=None, operation=None, relayed=False):
        given = json.loads(json.dumps(variables))  # all that passes to another process
        step = given["labrack_step"]
        self.runs.append((playbook, step))
        if log:
            Path(log).touch(0o600)
        try:
            if log and not relayed:
                print(f"PLAY [{playbook}: {step}]", flush=True)  # Ansible stops when it can't print
            self.before.get(step, lambda: None)()
            stats = getattr(self, f"_{playbook}")(step, given) or {}
            self.after.get(step, lambda: None)()
        except (Failure, OSError) as error:
            return Run(2, {"failures": [str(error)], "stats": {}}, "")
        return Run(0, {"failures": [], "stats": json.loads(json.dumps(stats))}, "")

    def _install(self, step, given):
        if step == "resolve":
            return self._resolve(given)
        self.docker.works = True
        if step == "deploy":
            self._pull(given)
            self._deploy(given, "unless-stopped")
            self._health(given)

    def _update(self, step, given):
        if step == "resolve":
            return self._resolve(given)
        if step == "pull":
            self._pull(given)
        if step in ("apply", "verify", "commit"):
            self._deploy(given, "unless-stopped" if step == "commit" else "no", start=step != "apply")
        if step in ("verify", "commit"):
            self._health(given)

    def _backup(self, step, given):
        replace = {}
        if given["labrack_live"]:  # the role's snapshot of a database that is in use
            live = Path(given["labrack_dir"]) / "data/mail/mailpit.db"
            copy = Path(given["labrack_staging"]) / "mailpit.db"
            copy.parent.mkdir(0o700)
            copy.write_bytes(live.read_bytes())
            replace = {"data/mail/mailpit.db": str(copy)}
        return {"bundle": bundle.create(given["labrack_bundle_path"], given["labrack_dir"],
                                        given["labrack_bundle_meta"], self.zstd, replace, given["labrack_mounts"])}

    def _restore(self, step, given):
        if step in ("unpack", "unpack-rollback"):
            meta = bundle.unpack(given["labrack_bundle_path"], given["labrack_staging"], given["labrack_app"],
                                 given["labrack_bundle_sha256"], self.zstd)
            return {"restore": {"meta": {key: value for key, value in meta.items() if key != "entries"}}}
        if step in ("place", "rollback"):
            place.swap(given["labrack_dir"], given["labrack_staging"], given["labrack_old"], given["labrack_mounts"],
                       files.copy)
        if step == "undo":
            place.undo(given["labrack_dir"], given["labrack_old"])
        if step in ("undo", "rollback") and not given["labrack_redeploy"]:
            self._remove(step, given)
        if step == "rollback" and given["labrack_redeploy"]:
            for restart in ("no", "unless-stopped"):
                self._deploy(given, restart)
                self._health(given)

    def _remove(self, _, given):
        self.docker.remove(given["labrack_project"])
        place.remove(Path(given["labrack_dir"]) / "docker-compose.yml")
        place.remove(Path(given["labrack_dir"]) / "config")

    def _resolve(self, given):
        found = {"app": None, "engine": None}
        if given["labrack_resolve_app"]:
            found["app"] = resolve.app(self.web, given["labrack_upstream"], given["labrack_components"])
        if given["labrack_resolve_engine"]:
            found["engine"] = resolve.engine(self.web, given["labrack_engine_repository"])
        return found

    def _pull(self, given):
        for item in given["labrack_artifacts"].values():
            self.docker.pull(f"{item['image']}:{item['tag']}@{item['digest']}")

    def _deploy(self, given, restart, start=True):
        directory = Path(given["labrack_dir"])
        for name in given["labrack_volumes"]:
            (directory / "data" / name).mkdir(parents=True, exist_ok=True)
        secrets = yaml.safe_load((directory / "secrets.yml").read_text()) or {}
        password = directory / "config/ui-auth"
        password.parent.mkdir(0o700, exist_ok=True)
        if not secrets:
            place.remove(password)
        elif not password.exists() or password.read_text() != secrets["ui_auth"] + "\n":
            password.write_text(secrets["ui_auth"] + "\n")
            os.utime(password, (0, zlib.crc32(password.read_bytes())))  # another content has another time
        text = compose.render(given["labrack_role"], given | {
            "labrack_restart": restart, "mailpit_secrets": secrets,
            "mailpit_password_file": {"stat": {"mtime": password.stat().st_mtime if secrets else None}}})
        (directory / "docker-compose.yml").write_text(text)
        self.docker.up(given["labrack_project"], compose.load(text)["services"], start)

    def _health(self, given):
        if not self.docker.healthy(given["labrack_project"]):
            raise Failure("Wait for the app's health check: Status code was 503 and not [200]")
