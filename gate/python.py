#!/usr/bin/env python3
"""Print the Python that the gate runs with: that of the engine's own pinned Ansible, built when it is not there.

The build is the engine's, so the gate tests what a guest gets. LABRACK_GATE_CACHE names another place for it.
"""
import contextlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = (os.environ.get("LABRACK_GATE_CACHE")
         or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "labrack-gate")
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "ansible/plugins/module_utils"))
os.environ["LABRACK_PREFIX"] = str(CACHE)
from labrack import Failure, fetch, runtime  # noqa: E402

try:
    with contextlib.redirect_stdout(sys.stderr):
        runtime.ensure(ROOT, fetch.Web())
except (Failure, OSError) as error:
    sys.exit(f"the Ansible runtime can't be prepared: {error}")
print(runtime.python(ROOT))
