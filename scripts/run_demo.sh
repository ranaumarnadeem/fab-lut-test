#!/bin/bash
# End to end on the FABulous demo fabric with a stored config set (no routing):
#   scripts/run_demo.sh [FABulous project] [config set] [run name] [sample]
# init + synth (build/fabtest/<fabric>), then results/<fabric>/<run>/: faultsim, report,
# export, Icarus replay of every exported config.
set -e
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROJ="${1:-${FABTEST_DEMO:-$ROOT/../ext/demo}}"
CFG="${2:-$ROOT/tests/golden/configs/v3.json}"
RUN="${3:-demo_v3}"
SAMPLE="${4:-2000}"
FT="$ROOT/scripts/fabtest"
export FABTEST_DIR="$PROJ" FABTEST_RUN="$RUN"   # the project and the run of every command below
"$FT" init
"$FT" synth
"$FT" sim --from "$CFG" --sample "$SAMPLE"
EXPORT=$("$FT" export --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["export"])')
"$EXPORT/tb/run_icarus.sh"
