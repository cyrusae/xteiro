#!/bin/bash
# usage: simrun.sh '<input script>' '<shot spec using SHOTS/>'  -- fresh SD each run
S=${XTEIRO_SIM_WORK:?set XTEIRO_SIM_WORK to a dir containing crossnext/}
rm -rf $S/sd $S/shots; mkdir -p $S/sd $S/shots
cp "${XTEIRO_EPUB:?set XTEIRO_EPUB}" $S/sd/paper.epub
if [ -n "$SIM_FONT_DIR" ]; then mkdir -p "$S/sd/fonts" && cp -R "$SIM_FONT_DIR" "$S/sd/fonts/"; mkdir -p $S/sd/.crosspoint && printf '{"sdFontFamilyName": "%s", "readerFontStorageVersion": 1%s}' "$(basename "$SIM_FONT_DIR")" "${SIM_EXTRA_SETTINGS:-}" > $S/sd/.crosspoint/settings.json; fi
if [ -n "$SIM_KOSYNC" ]; then mkdir -p $S/sd/.crosspoint && printf '{"cfgVersion":3,"username":"test","password":"secret","serverUrl":"%s","serverType":2,"matchMethod":1,"sendMetadata":false,"syncClippings":true,"syncBehavior":1}' "$SIM_KOSYNC" > $S/sd/.crosspoint/koreader.json; fi
if [ -n "$SIM_OPDS" ]; then mkdir -p $S/sd/.crosspoint && printf '{"servers":[{"name":"Zotero","url":"%s","username":"","password":""}]}' "$SIM_OPDS" > $S/sd/.crosspoint/opds.json; fi
cd $S/crossnext
CROSSPOINT_SIM_SD=$S/sd CROSSPOINT_SIM_HIDDEN=1 CROSSPOINT_SIM_INPUT_SCRIPT="$1" \
CROSSPOINT_SIM_SCREENSHOTS="${2//SHOTS/$S/shots}" timeout -s KILL 60 .pio/build/simulator_x4_pro/program > $S/sim.log 2>&1
echo EXIT $?
cd $S/shots && for f in *.bmp; do sips -Z 560 -s format png $f --out ${f%.bmp}.png >/dev/null; rm $f; done
ls $S/shots
