"""Installed Labrack engines: fetching a release, and removing those no app uses."""
import json
import os
import shutil
import tarfile

from . import Failure, fetch, paths, runtime, state

CONTRACT = 1  # what rack-engine and the playbooks of another release must agree on: ansible/README.md


def staging(operation_id):
    return paths.ENGINES / f".staging-{operation_id}"


def check(engine):
    try:
        contract = json.loads((engine / "ansible/engine.json").read_text())["contract"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Failure(f"{engine} is not a Labrack engine: {error!r}") from None
    if contract != CONTRACT:
        raise Failure(f"engine {engine.name} has contract {contract}, and this one can only hand over to {CONTRACT}; "
                      "update to an engine in between first")


def install(release, operation_id):
    """Download, verify and unpack a release, unless it is there. Returns its directory."""
    final = paths.ENGINES / release["release"]
    if not final.exists():
        temp = staging(operation_id)
        shutil.rmtree(temp, ignore_errors=True)
        temp.mkdir(0o755, parents=True)
        try:
            fetch.download(release["url"], temp / "archive", release["sha256"])
            with tarfile.open(temp / "archive") as tar:
                tar.extractall(temp / "tree", filter="data")
            tops = list((temp / "tree").iterdir())
            root = tops[0] if len(tops) == 1 and tops[0].is_dir() else temp / "tree"
            for script in ("bin/rack", "bin/rack-engine"):
                (root / script).chmod(0o755)
            check(root)
            root.chmod(0o755)
            os.sync()
            root.rename(final)
            state.sync_dir(paths.ENGINES)
        except (OSError, tarfile.TarError) as error:
            raise Failure(f"engine {release['release']} can't be unpacked: {error}") from None
        finally:
            shutil.rmtree(temp, ignore_errors=True)
    check(final)
    runtime.ensure(final)
    return final


def prune():
    """Remove engines, and then runtimes, that no instance refers to. An unreadable state stops it."""
    used = set()
    for file in paths.APPS.glob("*/*/state.json"):
        found = state.read(file)
        if found:
            pending = found.get("pending_operation") or {}
            used |= {found.get("engine_release"), (pending.get("target") or {}).get("engine_release")}
    engines = [path for path in paths.ENGINES.iterdir() if path.is_dir() and not path.name.startswith(".")]
    if not used & {path.name for path in engines}:
        return
    for path in engines:
        if path.name not in used:
            shutil.rmtree(path)
    runtimes = {runtime.path(path).name for path in engines if path.name in used}
    for path in paths.RUNTIMES.iterdir():
        if path.name not in runtimes and not path.name.startswith("."):
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path)
