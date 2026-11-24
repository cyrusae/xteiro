"""Runtime configuration, from the environment (and a .env file if present).

Everything that differs between "on my laptop" and "on the homelab" lives here.

  XTEIRO_DATA_DIR        where cache/, out/, pdfs/ and the sync database live
                         (default: the repo checkout; /data in the container)
  ZOTERO_API_KEY         if set, talk to api.zotero.org (works headless, no Zotero
                         desktop needed); otherwise use the desktop's local API
  ZOTERO_USER_ID         numeric user id (required with ZOTERO_API_KEY;
                         shown at zotero.org/settings/keys)
  ZOTERO_LOCAL_URL       local API base (default http://localhost:23119)
  ZOTERO_STORAGE         local Zotero storage dir (default ~/Zotero/storage);
                         used when present, else PDFs are downloaded via the API
  XTEIRO_TAG             Zotero tag that marks items to send (default "to-xteink"; "" to disable)
  XTEIRO_COLLECTION      Zotero collection (name or key) whose items, incl. subcollections,
                         are also sent (optional)
  XTEIRO_ON_FINISH       what "Finish book" + Sync on the device does in Zotero:
                         "remove" (default: drop the send tag and leave the collection),
                         "keep" (only add the finished tag), or "none"
  XTEIRO_FINISHED_TAG    tag added when a book is finished (default "xteink-read"; "" for none)
  XTEIRO_ANNOTATION_TAG  tag put on highlights created from the device (default "xteink")
  XTEIRO_HIGHLIGHT_COLOR color of those highlights: a Zotero color name (yellow, red, green,
                         blue, purple, magenta, orange, gray) or #rrggbb (default yellow)
  XTEIRO_SKIP_FINISHED   "1" to leave out items carrying XTEIRO_FINISHED_TAG even if they are
                         tagged/in the collection (default: selection wins, see README)
  XTEIRO_DEVICE_DELETES  "keep" (default): deleting a highlight on the device leaves Zotero alone;
                         "delete": also delete the Zotero highlight xteiro created for it
  XTEIRO_PROGRESS_FIELD  Extra-field name for reading progress written to Zotero
                         (default "Xteink-Progress"; "" to not write progress)
  XTEIRO_PUSH_HIGHLIGHTS "0" to stop sending Zotero highlights/underlines to the device (default on)
  XTEIRO_SYNC_USER / XTEIRO_SYNC_PASSWORD   credentials the device uses (sync + OPDS)
  XTEIRO_PUBLIC_URL      how the device reaches the server, for OPDS links (optional)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load_dotenv(path: Path | None = None) -> None:
    for env in [path] if path else [Path.cwd() / ".env", REPO / ".env"]:
        if env and env.exists():
            for line in env.read_text().splitlines():
                k, sep, v = line.strip().partition("=")
                if sep and not k.startswith("#"):
                    os.environ.setdefault(k.strip().removeprefix("export "), v.strip().strip("\"'"))


@dataclass(frozen=True)
class Config:
    data_dir: Path
    zotero_api_key: str | None
    zotero_user_id: str | None
    zotero_local_url: str
    zotero_storage: Path
    tag: str
    collection: str | None
    on_finish: str
    finished_tag: str
    annotation_tag: str
    highlight_color: str
    push_highlights: bool
    device_deletes: str
    progress_field: str
    skip_finished: bool
    sync_user: str | None
    sync_password: str | None
    public_url: str | None

    @property
    def cache(self) -> Path:
        return self.data_dir / "cache"

    @property
    def out(self) -> Path:
        return self.data_dir / "out"

    @property
    def library_dir(self) -> Path:
        """EPUBs managed by `xteiro pull` (served over OPDS)."""
        return self.out / "library"

    @property
    def pdfs(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def web(self) -> bool:
        return bool(self.zotero_api_key)


# Zotero's built-in highlight palette (what the reader's color picker uses).
ZOTERO_COLORS = {"yellow": "#ffd400", "red": "#ff6666", "green": "#5fb236", "blue": "#2ea8e5",
                 "purple": "#a28ae5", "magenta": "#e56eee", "orange": "#f19837", "gray": "#aaaaaa",
                 "grey": "#aaaaaa"}


def parse_color(v: str) -> str:
    v = v.strip().lower()
    if v in ZOTERO_COLORS:
        return ZOTERO_COLORS[v]
    if re.fullmatch(r"#?[0-9a-f]{6}", v):
        return "#" + v.lstrip("#")
    raise SystemExit(f"XTEIRO_HIGHLIGHT_COLOR {v!r}: use a Zotero color name ({', '.join(ZOTERO_COLORS)}) or #rrggbb")


@lru_cache
def get() -> Config:
    load_dotenv()
    e = os.environ.get
    if e("ZOTERO_API_KEY") and not e("ZOTERO_USER_ID"):
        raise SystemExit("ZOTERO_API_KEY is set but ZOTERO_USER_ID is not (see zotero.org/settings/keys)")
    if (e("XTEIRO_ON_FINISH") or "remove").lower() not in ("remove", "keep", "none"):
        raise SystemExit("XTEIRO_ON_FINISH must be remove, keep or none")
    if (e("XTEIRO_DEVICE_DELETES") or "keep").lower() not in ("keep", "delete"):
        raise SystemExit("XTEIRO_DEVICE_DELETES must be keep or delete")
    return Config(
        data_dir=Path(e("XTEIRO_DATA_DIR") or REPO).expanduser().resolve(),
        zotero_api_key=e("ZOTERO_API_KEY") or None,
        zotero_user_id=e("ZOTERO_USER_ID") or None,
        zotero_local_url=(e("ZOTERO_LOCAL_URL") or "http://localhost:23119").rstrip("/"),
        zotero_storage=Path(e("ZOTERO_STORAGE") or Path.home() / "Zotero" / "storage").expanduser(),
        tag=e("XTEIRO_TAG", "to-xteink"),
        collection=e("XTEIRO_COLLECTION") or None,
        on_finish=(e("XTEIRO_ON_FINISH") or "remove").lower(),
        finished_tag=e("XTEIRO_FINISHED_TAG", "xteink-read"),
        annotation_tag=e("XTEIRO_ANNOTATION_TAG") or "xteink",
        highlight_color=parse_color(e("XTEIRO_HIGHLIGHT_COLOR") or "yellow"),
        push_highlights=(e("XTEIRO_PUSH_HIGHLIGHTS") or "1").lower() not in ("0", "false", "no", "off"),
        device_deletes=(e("XTEIRO_DEVICE_DELETES") or "keep").lower(),
        progress_field=e("XTEIRO_PROGRESS_FIELD", "Xteink-Progress"),
        skip_finished=(e("XTEIRO_SKIP_FINISHED") or "").lower() in ("1", "true", "yes", "on"),
        sync_user=e("XTEIRO_SYNC_USER") or None,
        sync_password=e("XTEIRO_SYNC_PASSWORD") or None,
        public_url=(e("XTEIRO_PUBLIC_URL") or "").rstrip("/") or None,
    )
