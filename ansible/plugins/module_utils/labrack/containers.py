"""The running side of a Compose project, found by label, so it works whatever its Compose file says."""
import shutil
import subprocess

from . import Failure


class Docker:
    """The docker command."""

    def is_installed(self):
        return bool(shutil.which("docker"))

    def running(self, project):
        """The names of the project's running containers."""
        return sorted(self._run("ps", "--filter", f"label=com.docker.compose.project={project}",
                                "--format", "{{.Names}}"))

    def stop(self, names):
        self._run("stop", *names)

    def start(self, names):
        self._run("start", *names)

    def _run(self, *args):
        try:
            done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Failure(f"docker {args[0]}: {error}") from None
        if done.returncode:
            raise Failure(f"docker {args[0]} failed: {(done.stderr or done.stdout).strip()}")
        return done.stdout.split()


def stop(docker, project):
    names = docker.running(project)
    if names:
        docker.stop(names)
    left = docker.running(project)
    if left:
        raise Failure(f"still running after docker stop: {', '.join(left)}")


def start(docker, names):
    if names:
        docker.start(names)
