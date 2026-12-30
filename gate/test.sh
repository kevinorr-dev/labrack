#!/usr/bin/env bash
# Run every gate/test-*.py suite. No lab access and no private values are needed.
set -euo pipefail
cd "$(dirname "$0")/.."
for suite in gate/test-*.py; do
  echo "== $suite"
  python3 "$suite"
done
