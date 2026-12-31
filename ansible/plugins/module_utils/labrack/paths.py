"""Where things live in a guest. LABRACK_PREFIX moves all of it under another directory, for tests."""
import os
from pathlib import Path

PREFIX = Path(os.environ.get("LABRACK_PREFIX") or "/")
OPT = PREFIX / "opt/labrack"
APPS = OPT / "apps"
ENGINES = OPT / "engine"
RUNTIMES = OPT / "runtime"
LOGS = PREFIX / "var/log/labrack"
DOCKER = PREFIX / "var/lib/docker"
