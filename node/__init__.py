"""What `labrack` runs after its bootstrap: on the caller's machine, and on the Proxmox node that owns the guest.

Only the standard library of the `python3` that is there, from Python 3.9 on. See README.md.
"""
import sys


class Failure(Exception):
    """Something the operator should read as one line."""


class Elsewhere(Exception):
    """This work belongs to another node of the cluster, named here. Nothing has been changed yet."""

    def __init__(self, name, address):
        super().__init__(name)
        self.name, self.address = name, address


class Output:
    """Standard output. When nobody can read it any more, that is remembered and never stops the work."""
    lost = False

    @classmethod
    def write(cls, text):
        if cls.lost:
            return
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except (OSError, ValueError):
            cls.lost = True


def say(text):
    Output.write(f"labrack: {text}\n")
