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
  XTEIRO_TAG             Zotero tag that marks items to send (default "to-xteink")
  XTEIRO_ANNOTATION_TAG  tag put on highlights created from the device (default "xteink")
  XTEIRO_SYNC_USER / XTEIRO_SYNC_PASSWORD   credentials the device uses (sync + OPDS)
  XTEIRO_PUBLIC_URL      how the device reaches the server, for OPDS links (optional)
"""

from __future__ import annotations

import os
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
    annotation_tag: str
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


@lru_cache
def get() -> Config:
    load_dotenv()
    e = os.environ.get
    if e("ZOTERO_API_KEY") and not e("ZOTERO_USER_ID"):
        raise SystemExit("ZOTERO_API_KEY is set but ZOTERO_USER_ID is not (see zotero.org/settings/keys)")
    return Config(
        data_dir=Path(e("XTEIRO_DATA_DIR") or REPO).expanduser().resolve(),
        zotero_api_key=e("ZOTERO_API_KEY") or None,
        zotero_user_id=e("ZOTERO_USER_ID") or None,
        zotero_local_url=(e("ZOTERO_LOCAL_URL") or "http://localhost:23119").rstrip("/"),
        zotero_storage=Path(e("ZOTERO_STORAGE") or Path.home() / "Zotero" / "storage").expanduser(),
        tag=e("XTEIRO_TAG") or "to-xteink",
        annotation_tag=e("XTEIRO_ANNOTATION_TAG") or "xteink",
        sync_user=e("XTEIRO_SYNC_USER") or None,
        sync_password=e("XTEIRO_SYNC_PASSWORD") or None,
        public_url=(e("XTEIRO_PUBLIC_URL") or "").rstrip("/") or None,
    )
