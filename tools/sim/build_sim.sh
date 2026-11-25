#!/bin/bash
# Build the CrossNext desktop simulator used by `pytest --sim` and tools/simrun.sh.
# usage: tools/sim/build_sim.sh <work dir>      (creates <work dir>/crossnext)
# then:  export XTEIRO_SIM_WORK=<work dir>
# Needs: git, uv (for uvx platformio), SDL2 (`brew install sdl2`).
set -euo pipefail
WORK=${1:?usage: build_sim.sh <work dir>}
REPO=https://github.com/manuelx900/CrossNext.git
COMMIT=cff0f52   # what xteiro's offsets, touch scripts and tests were verified against
HERE=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$WORK"; cd "$WORK"
[ -d crossnext ] || git clone --filter=blob:limit=300k --branch xteink "$REPO" crossnext
cd crossnext
git fetch -q origin xteink || true
git checkout -q "$COMMIT"
PIO="uvx --from platformio pio"
$PIO pkg install -e simulator_x4_pro
python3 "$HERE/patch_sim.py" "$PWD"
# The fork's pre-build scripts may update the simulator library; patch again and retry once.
if ! $PIO run -e simulator_x4_pro > simbuild.log 2>&1; then
  python3 "$HERE/patch_sim.py" "$PWD"
  $PIO run -e simulator_x4_pro > simbuild.log 2>&1 || { tail -40 simbuild.log; exit 1; }
fi
ls -la .pio/build/simulator_x4_pro/program
echo "OK. export XTEIRO_SIM_WORK=$WORK"
