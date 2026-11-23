#!/bin/bash
# usage: simrun.sh '<input script>' '<shot spec using SHOTS/>'  -- fresh SD each run
S=${XTEIRO_SIM_WORK:?set XTEIRO_SIM_WORK to a dir containing crossnext/}
rm -rf $S/sd $S/shots; mkdir -p $S/sd $S/shots
cp "${XTEIRO_EPUB:?set XTEIRO_EPUB}" $S/sd/paper.epub
cd $S/crossnext
CROSSPOINT_SIM_SD=$S/sd CROSSPOINT_SIM_HIDDEN=1 CROSSPOINT_SIM_INPUT_SCRIPT="$1" \
CROSSPOINT_SIM_SCREENSHOTS="${2//SHOTS/$S/shots}" timeout 90 .pio/build/simulator_x4_pro/program > $S/sim.log 2>&1
echo EXIT $?
cd $S/shots && for f in *.bmp; do sips -Z 560 -s format png $f --out ${f%.bmp}.png >/dev/null; rm $f; done
ls $S/shots
