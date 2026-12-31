"""Another machine that has Proxmox, over SSH: one session for each method and no decisions.

What it makes there is one directory, /tmp/labrack.<random>, which only root can read.
"""
import re
import shlex
import subprocess

from . import Failure

OPTIONS = ("-e", "none", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4")
DIRECTORY = re.compile(r"/tmp/labrack\.[A-Za-z0-9]{10}")
OPEN = """umask 077 && d=$(mktemp -d /tmp/labrack.XXXXXXXXXX) || exit 1
if cat > "$d/archive" && echo "$1  $d/archive" | sha256sum --check --quiet - >&2 && mkdir "$d/tree" \\
    && tar -xzf "$d/archive" -C "$d/tree" --no-same-owner --strip-components="$2" && echo "$d"
then exit 0; fi
rm -rf "$d"; exit 1"""
CLOSE = """if [ -s "$1/pid" ] && p=$(cat "$1/pid") && kill "$p" 2>/dev/null
then n=0; while kill -0 "$p" 2>/dev/null && [ $n -lt 100 ]; do sleep 0.1; n=$((n+1)); done; fi
rm -rf "$1\""""


class SSH:
    def __init__(self, target, options=(), via=None):
        """`via` is the machine from which this one is reached. Without a target it is this one, which needs no SSH."""
        self.target, self.options, self.via = target, tuple(options), via

    def to_node(self, name, address):
        """Another node of the cluster, reached from this one as Proxmox itself does it."""
        return SSH(f"root@{address}", ("-o", "BatchMode=yes", "-o", f"HostKeyAlias={name}", "-o",
                                       f"UserKnownHostsFile=/etc/pve/nodes/{name}/ssh_known_hosts", "-o",
                                       "GlobalKnownHostsFile=none"), self)

    def open(self, archive, sha256, strip):
        """Copy a release archive there, check it there and unpack it. Returns the directory that holds it."""
        with open(archive, "rb") as file:
            done = self._run(OPEN, sha256, str(strip), stdin=file, stdout=subprocess.PIPE)
        directory = done.stdout.decode(errors="replace").strip()
        if done.returncode or not DIRECTORY.fullmatch(directory):
            raise Failure(f"{self.target}: the archive could not be copied and verified there")
        return directory

    def put(self, directory, name, source):
        with open(source, "rb") as file:
            done = self._run('umask 077; cat > "$1/$2"', directory, name, stdin=file)
        if done.returncode:
            raise Failure(f"{self.target}: {source} could not be copied there")

    def fetch(self, directory, name, out):
        """Write a file from there to an open file. Returns whether all of it was sent."""
        return self._run('exec cat "$1/$2"', directory, name, stdout=out).returncode == 0

    def run(self, directory, arguments, environ):
        """Run `node/` there, with its output here. Returns its exit code."""
        command = ["python3", "-I", "-B", f"{directory}/tree/node", "--work", directory, "--job", *arguments]
        return self._run('echo $$ > "$1/pid"; shift; exec env "$@"', directory,
                         *(f"{name}={value}" for name, value in environ.items()), *command).returncode

    def close(self, directory):
        """End what still runs there and remove the directory. The work inside a guest goes on."""
        return self._run(CLOSE, directory).returncode == 0

    def command(self, words):
        """What to run here so that these words run there."""
        if not self.target:
            return list(words)
        command = ["ssh", *OPTIONS, *self.options, "--", self.target, shlex.join(words)]
        return self.via.command(command) if self.via else command

    def _run(self, script, *arguments, stdin=subprocess.DEVNULL, stdout=None):
        try:
            return subprocess.run(self.command(["sh", "-c", script, "labrack", *arguments]), stdin=stdin, stdout=stdout)
        except OSError as error:
            raise Failure(f"ssh can't be started: {error}") from None
