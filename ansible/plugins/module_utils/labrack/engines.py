"""Installed Labrack engines: fetching a release, and removing those no app uses."""
import ast
import json
import os
import shutil
import sys
import tarfile

from . import Failure, fetch, paths, runtime, state, tell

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


def install(release, operation_id, web, ansible):
    """Download, verify and unpack a release, unless it is there. Returns its directory."""
    final = paths.ENGINES / release["release"]
    if not final.exists():
        temp = staging(operation_id)
        shutil.rmtree(temp, ignore_errors=True)
        temp.mkdir(0o755, parents=True)
        try:
            fetch.download(web, release["url"], temp / "archive", release["sha256"], release["size"])
            with tarfile.open(temp / "archive") as tar:
                tar.extractall(temp / "tree", filter="data")
            tops = list((temp / "tree").iterdir())
            root = tops[0] if len(tops) == 1 and tops[0].is_dir() else temp / "tree"
            for script in ("bin/rack", "bin/rack-engine"):
                (root / script).chmod(0o755)
            check(root)
            root.chmod(0o755)
            os.sync()
            try:
                root.rename(final)
            except OSError:
                if not final.exists():  # else another instance's update unpacked the same release first
                    raise
            state.sync_dir(paths.ENGINES)
        except (OSError, tarfile.TarError) as error:
            raise Failure(f"engine {release['release']} can't be unpacked: {error}") from None
        finally:
            shutil.rmtree(temp, ignore_errors=True)
    check(final)
    ansible.ensure(final)
    return final


def _shim_constants(path):
    tree = ast.parse(path.read_text())
    found = {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
             if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id in ("SHIM_VERSION", "SCHEMA_VERSIONS")}
    return int(found["SHIM_VERSION"]), set(found["SCHEMA_VERSIONS"])


def update_shim(engine):
    """Replace /usr/local/bin/rack when engine's shim is newer and still reads every state the current one does.

    Every writer, which bin/rack is too, holds the lock on its directory from reading the current one to replacing it.
    """
    shim = paths.PREFIX / "usr/local/bin/rack"
    theirs = engine / "bin/rack"
    if not shim.is_file() or paths.ENGINES.resolve() in shim.resolve().parents:
        return
    target = shim.resolve()
    try:
        with state.locked(target.parent):
            cur_version, cur_schemas = _shim_constants(target)
            new_version, new_schemas = _shim_constants(theirs)
            if new_version <= cur_version or not new_schemas >= cur_schemas:
                return
            temp = target.with_name(f".{target.name}.{os.getpid()}")
            try:
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
                with open(fd, "wb") as file:
                    file.write(theirs.read_bytes())
                    file.flush()
                    os.fchmod(fd, 0o755)
                    os.fsync(fd)
                os.replace(temp, target)
                state.sync_dir(target.parent)
            finally:
                temp.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, SyntaxError, TypeError) as error:
        tell(f"warning: {shim} was not updated from engine {engine.name}: {error}", sys.stderr)


def require(engine):
    """Before an operation begins, under the lock on apps/: refuse an engine that prune() has removed meanwhile."""
    if not (engine / "bin/rack-engine").is_file() or not runtime.is_ready(engine):
        raise Failure(f"engine {engine.name} is no longer installed: another rack has removed it; try again")


def prune():
    """Remove engines, and then runtimes, that no instance refers to. An unreadable state stops it.

    An operation names its engines in state.json before it unpacks or changes anything. Such a claim takes the lock on
    apps/, so it comes before the states are read here, or after what they don't name is gone.
    """
    with state.locked(paths.APPS):
        used = set()
        for file in paths.APPS.glob("*/*/state.json"):
            found = state.read(file)
            if found:
                pending = found.get("pending_operation") or {}
                if pending and state.is_active(pending):
                    return
                used |= {found.get("engine_release"), (pending.get("target") or {}).get("engine_release")}
        engines = [path for path in paths.ENGINES.iterdir() if path.is_dir() and not path.name.startswith(".")]
        if not used & {path.name for path in engines}:
            return
        runtimes = {runtime.path(path).name for path in engines if path.name in used}
        _remove(paths.ENGINES, [path for path in engines if path.name not in used])
        with state.locked(paths.RUNTIMES):  # where ensure() puts a finished one
            _remove(paths.RUNTIMES, [path for path in paths.RUNTIMES.iterdir()
                                     if path.name not in runtimes and not path.name.startswith(".")])


def _remove(directory, unused):
    """Rename each before deleting it, so that being cut off leaves none that looks whole. The next prune ends that."""
    for path in unused:
        if path.is_symlink():
            path.unlink()
        else:
            path.rename(directory / f".unused-{os.getpid()}-{path.name}")
    for path in directory.glob(".unused-*"):
        shutil.rmtree(path)
