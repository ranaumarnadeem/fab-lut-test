# Tool locations for this checkout. Source before running anything: . scripts/env.sh
# Defaults assume ../ext next to this repo (FABulous venv with yowasp-yosys); override as needed.
_FABTEST_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_FABTEST_EXT="${FABLUT_EXT:-$_FABTEST_ROOT/../ext}"
_FABTEST_EXT="${FABTEST_EXT:-$_FABTEST_EXT}"
export FABLUT_VENV="${FABTEST_VENV:-${FABLUT_VENV:-$_FABTEST_EXT/venv}}"   # FABLUT_*: the older names
export FABTEST_VENV="$FABLUT_VENV"
export YOSYS="${YOSYS:-yowasp-yosys}"
export PYTHONPATH="$_FABTEST_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

if [ -f "$FABLUT_VENV/bin/activate" ]; then
    . "$FABLUT_VENV/bin/activate"
fi
