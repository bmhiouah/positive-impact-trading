#!/bin/zsh
# Double-click on macOS for a local review. No Gateway process is launched.
set -eu
cd "$(dirname "$0")/.."
exec "${PIT_PYTHON:-$HOME/miniconda3/envs/py314/bin/python}" scripts/run_audit.py
