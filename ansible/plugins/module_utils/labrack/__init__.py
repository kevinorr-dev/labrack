"""What `rack-engine` and the Ansible modules share. Standard library only, except manifest.py (PyYAML)."""


class Failure(Exception):
    """Something the operator should read as one line."""


def tell(text, stream):
    """Print progress or a warning. When nobody can read it, that never stops the work or its recovery."""
    try:
        print(f"rack: {text}", file=stream, flush=True)
    except (OSError, ValueError):  # a full disk, a closed pipe, or a character that the terminal doesn't have
        pass
