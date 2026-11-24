"""End to end against the real firmware (pytest --sim).

Needs the CrossNext desktop simulator built per tools/SIMULATOR.md, located via
XTEIRO_SIM_WORK (dir containing crossnext/.pio/build/simulator_x4_pro/program),
and a corpus PDF. The device highlights by touch, syncs over "Wi-Fi" to a real
xteiro server (dry run: Zotero is never written), and the test checks the clip
arrives with offsets that map back to the right PDF words. Also checks that
"Finish book" + sync is recognised.

The touch coordinates follow the default font/layout; if the firmware changes
its menus, update the input scripts here (screenshots go to tmp for debugging).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import corpus_pdf

pytestmark = pytest.mark.sim

PAPER = "RTSZZJMV"  # Metaphor Is Not All Attention Needs
EXPECT = "on specific poetic devices, on a failure"

OPEN = "1500:ENTER;3000:ENTER;9000:DOWN;10000:DOWN;11000:DOWN"
HIGHLIGHT = "12500:TAP:28,64,900;14000:SWIPE:57,96,440,102,1200;16500:TAP:60,54"
SYNC_FROM_READER = "19000:ENTER;21500:TAP:384,753;23500:SWIPE:240,680,240,360,300;24800:SWIPE:240,680,240,360,300;27000:TAP:120,676;30500:TAP:86,286"
FINISH_THEN_SYNC = ("9000:DOWN;11000:ENTER;13500:TAP:384,753;15500:SWIPE:240,680,240,360,300;16800:SWIPE:240,680,240,360,300;"
                    "19000:TAP:120,460;21000:TAP:240,490;23500:TAP:31,49;26000:ENTER;28000:TAP:384,753;"
                    "30000:SWIPE:240,680,240,360,300;31300:SWIPE:240,680,240,360,300;33500:TAP:120,676;37000:TAP:86,286")


def _program() -> Path:
    work = os.environ.get("XTEIRO_SIM_WORK")
    if not work:
        pytest.skip("set XTEIRO_SIM_WORK (see tools/SIMULATOR.md)")
    p = Path(work) / "crossnext/.pio/build/simulator_x4_pro/program"
    if not p.exists():
        pytest.skip(f"simulator not built: {p}")
    return p


def run_sim(sd: Path, script: str, shots: Path, timeout=70) -> str:
    prog = _program()
    shots.mkdir(exist_ok=True)
    env = {**os.environ, "CROSSPOINT_SIM_SD": str(sd), "CROSSPOINT_SIM_HIDDEN": "1",
           "CROSSPOINT_SIM_INPUT_SCRIPT": script,
           "CROSSPOINT_SIM_SCREENSHOTS": f"{script.rsplit(';', 1)[0].split(':')[0]}:{shots}/last.bmp"}
    r = subprocess.run([str(prog)], cwd=prog.parents[4], env=env, capture_output=True, text=True, timeout=timeout)
    return r.stdout + r.stderr


@pytest.fixture
def book(data_dir, tmp_path):
    from xteiro.build import build
    from xteiro.zotero import Item

    pdf = corpus_pdf(PAPER)
    if pdf is None:
        pytest.skip(f"{PAPER} PDF not available")
    item = Item(key="46C5YRMV", attachment_key=PAPER, pdf=pdf, title="Metaphor Is Not All Attention Needs",
                creators=["Olga Sorokoletova"])
    epub = build(PAPER, data_dir / "out", item=item)
    prov = json.loads((data_dir / "cache" / PAPER / "provenance.json").read_text())
    return epub, prov


@pytest.fixture
def server(data_dir, monkeypatch):
    from xteiro import library, server as srv

    got = {"clips": [], "finished": []}
    real_import = srv.import_clips

    def record(prov, clips, apply, log=print):
        got["clips"] += clips
        return real_import(prov, clips, False, log=lambda *_: None)  # dry run: maps, never writes

    monkeypatch.setattr(srv, "import_clips", record)
    monkeypatch.setattr(library, "mark_finished", lambda key, apply, log=print: got["finished"].append(key))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    srv.Handler.apply = False
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", got
    httpd.shutdown()


def _sd(tmp_path: Path, epub: Path, server_url: str) -> Path:
    sd = tmp_path / "sd"
    (sd / ".crosspoint").mkdir(parents=True)
    shutil.copy(epub, sd / "paper.epub")
    (sd / ".crosspoint/koreader.json").write_text(json.dumps({
        "cfgVersion": 3, "username": "test", "password": "secret", "serverUrl": server_url, "serverType": 2,
        "matchMethod": 1, "sendMetadata": False, "syncClippings": True, "syncBehavior": 1}))
    return sd


def test_highlight_syncs_and_maps_to_pdf(book, server, tmp_path):
    from xteiro.clippings import map_clip

    epub, prov = book
    url, got = server
    sd = _sd(tmp_path, epub, url)
    log = run_sim(sd, f"{OPEN};{HIGHLIGHT};{SYNC_FROM_READER};46000:QUIT", tmp_path / "shots")
    kindle = (sd / "My Clippings.txt").read_text() if (sd / "My Clippings.txt").exists() else ""
    assert EXPECT in kindle, f"highlight not made on device (touch script out of date?)\n{log[-2000:]}"
    assert got["clips"], f"device didn't upload the clip\n{log[-2000:]}"
    clip = got["clips"][0]
    assert clip.text == EXPECT and clip.end - clip.start == len(EXPECT)
    (h,) = map_clip(prov, clip)
    assert h["page"] == 0 and h["text"] == EXPECT


def test_finish_book_is_reported(book, server, tmp_path):
    epub, prov = book
    url, got = server
    sd = _sd(tmp_path, epub, url)
    log = run_sim(sd, f"1500:ENTER;3000:ENTER;{FINISH_THEN_SYNC};52000:QUIT", tmp_path / "shots", timeout=80)
    assert re.search(r'"percentage":1[,}]', log), log[-2000:]
    assert got["finished"] == [prov["zotero_item"]]
