#!/usr/bin/env bash
# Run the gate: every unit and integration test, and the proofs in gate/proofs/active. See gate/README.md.
set -euo pipefail
gate=$(dirname "$0")
python=$(python3 "$gate/python.py")
exec "$python" "$gate/run.py" "$@"
