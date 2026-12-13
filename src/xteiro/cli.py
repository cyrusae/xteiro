"""xteiro command line.

  xteiro pull                  build/refresh EPUBs for items tagged XTEIRO_TAG
  xteiro serve [--apply]       OPDS + highlight sync server (optionally --pull-every N)
  xteiro build <attachment>    build one attachment's EPUB (debugging)
  xteiro layout <attachment>   draw the extractor's blocks onto a copy of the PDF (debugging)
  xteiro import-sd <sd_root>   import highlights from an SD card instead of Wi-Fi
  xteiro receipts [document]   inspect clipping, progress and finish receipts
  xteiro config                show the effective configuration
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import config


def main() -> None:
    ap = argparse.ArgumentParser(prog="xteiro", description="Zotero <-> Xteink X4 round trip")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pull", help="build EPUBs for tagged Zotero items")
    p.add_argument("--force", action="store_true", help="rebuild everything")
    p.add_argument("--no-prune", action="store_true", help="keep books whose tag was removed")

    p = sub.add_parser("serve", help="run the OPDS + sync server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8722)
    p.add_argument("--apply", action="store_true", help="apply eligible clipping, progress and finish updates to Zotero (default: dry run)")
    p.add_argument("--pull-every", type=float, metavar="MIN", help="re-pull the tag every MIN minutes")

    p = sub.add_parser("build", help="build one attachment's EPUB")
    p.add_argument("attachment_key")
    p.add_argument("--out", type=Path)

    p = sub.add_parser("layout", help="overlay extracted blocks on the PDF (debugging)")
    p.add_argument("source", help="attachment key, or a path to a PDF")
    p.add_argument("--pages", help="1-based pages to keep, e.g. 3-5,9 (default: all)")
    p.add_argument("--png", type=int, default=0, metavar="DPI", help="also write PNGs of --pages")
    p.add_argument("--out", type=Path, help="output PDF (default: <data dir>/layout/<name>.layout.pdf)")

    p = sub.add_parser("import-sd", help="import highlights from a mounted SD card")
    p.add_argument("sd", type=Path)
    p.add_argument("--apply", action="store_true")

    p = sub.add_parser("receipts", help="show Zotero sync status for clippings, reading progress, and completion")
    p.add_argument("document", nargs="?", help="filter by reader document hash")
    p.add_argument("--apply-held", action="store_true", help="queue this document’s dry-run and legacy receipts")

    sub.add_parser("config", help="print effective configuration")

    a = ap.parse_args()
    if a.cmd == "pull":
        from .library import pull

        s = pull(prune=not a.no_prune, force=a.force)
        raise SystemExit(1 if s["failed"] else 0)
    if a.cmd == "serve":
        from .server import serve

        serve(a.host, a.port, a.apply, a.pull_every)
    if a.cmd == "build":
        from .build import build

        build(a.attachment_key, a.out or config.get().out)
    if a.cmd == "layout":
        from .layoutdebug import render

        src = Path(a.source).expanduser()
        if not src.is_file():
            hits = sorted((config.get().zotero_storage / a.source).glob("*.pdf"))
            if not hits:
                ap.error(f"no PDF for {a.source} under {config.get().zotero_storage}")
            src = hits[0]
        pages = None
        if a.pages:
            pages = []
            for part in a.pages.split(","):
                lo, _, hi = part.partition("-")
                pages += range(int(lo), int(hi or lo) + 1)
        out = a.out or config.get().data_dir / "layout" / f"{src.stem}.layout.pdf"
        for f in render(src, out, pages, a.png):
            print(f)
    if a.cmd == "import-sd":
        from .clippings import find_provenance, import_clips, load_stores

        for store in load_stores(a.sd):
            prov = find_provenance(store, a.sd)
            if prov:
                import_clips(prov, store.clips, a.apply)
            else:
                print(f"skip (unknown or ambiguous EPUB build): {store.title}")
    if a.cmd == "receipts":
        from .server import receipts

        if a.apply_held and not a.document:
            ap.error("--apply-held requires a document hash")
        print(json.dumps(receipts(a.document, a.apply_held), ensure_ascii=False, indent=2))
    if a.cmd == "config":
        c = config.get()
        for k, v in vars(c).items():
            if k in ("zotero_api_key", "sync_password") and v:
                v = "<set>"
            print(f"{k:18} {v}")
        print(f"{'zotero backend':18} {'web (api.zotero.org)' if c.web else 'local desktop API'}")


if __name__ == "__main__":
    main()
