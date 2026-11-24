#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -d "venv" ]; then
    source venv/bin/activate
fi
PYTHONPATH=. python src/main.py "$@"

