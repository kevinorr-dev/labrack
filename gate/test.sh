#!/usr/bin/env bash
# Run the gate: every unit and integration test, and the proofs in gate/proofs/active. See gate/README.md.
set -euo pipefail
exec python3 "$(dirname "$0")/run.py" "$@"
