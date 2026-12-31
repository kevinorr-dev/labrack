"""What `rack-engine` and the Ansible modules share. Only the standard library, and PyYAML for what reads settings."""
import sys


class Failure(Exception):
    """Something the operator should read as one line."""


class HandOver(Exception):
    """This command is for another release's engine, whose program is named here. Nothing has been claimed yet."""

    def __init__(self, program):
        super().__init__(str(program))
        self.program = program


def tell(text, stream):
    """Print progress or a warning. When nobody can read it, that never stops the work or its recovery."""
    try:
        print(f"rack: {text}", file=stream, flush=True)
    except (OSError, ValueError):  # a full disk, a closed pipe, or a character that the terminal doesn't have
        pass


def say(text):
    tell(text, sys.stdout)
