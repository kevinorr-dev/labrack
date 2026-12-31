"""What `rack-engine` and the Ansible modules share. Standard library only, except manifest.py (PyYAML)."""


class Failure(Exception):
    """Something the operator should read as one line."""
