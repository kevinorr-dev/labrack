"""The running side of a Compose project, found by label, so it works whatever its Compose file says."""
import subprocess

from . import Failure


def _docker(*args):
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Failure(f"docker {args[0]}: {error}") from None
    if done.returncode:
        raise Failure(f"docker {args[0]} failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout.split()


def running(project):
    """The names of the project's running containers."""
    return sorted(_docker("ps", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Names}}"))


def stop(project):
    names = running(project)
    if names:
        _docker("stop", *names)
    left = running(project)
    if left:
        raise Failure(f"still running after docker stop: {', '.join(left)}")


def start(names):
    if names:
        _docker("start", *names)
