"""Read item metadata from the Zotero 7 local API (Zotero must be running)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import httpx

BASE = "http://localhost:23119/api/users/0"
STORAGE = Path.home() / "Zotero" / "storage"


@dataclass
class Item:
    key: str  # parent item key
    attachment_key: str
    pdf: Path
    title: str
    creators: list[str] = field(default_factory=list)  # "First Last"
    date: str = ""
    doi: str = ""
    citekey: str = ""
    publication: str = ""
    language: str = "en"
    abstract: str = ""

    @property
    def short_author(self) -> str:
        """Author string for the device's 'Title (Author)' clipping header."""
        if not self.creators:
            return "Unknown"
        last = self.creators[0].split()[-1]
        return last if len(self.creators) == 1 else f"{last} et al."


def _get(path: str) -> dict | list:
    r = httpx.get(f"{BASE}/{path}", timeout=10)
    r.raise_for_status()
    return r.json()


def load(attachment_key: str) -> Item:
    att = _get(f"items/{attachment_key}")["data"]
    parent_key = att.get("parentItem")
    if not parent_key:
        raise SystemExit(f"{attachment_key} has no parent item")
    d = _get(f"items/{parent_key}")["data"]
    pdf = STORAGE / attachment_key / att["filename"]
    creators = [
        " ".join(x for x in (c.get("firstName", ""), c.get("lastName", "")) if x) or c.get("name", "")
        for c in d.get("creators", [])
        if c.get("creatorType") in ("author", "editor")
    ]
    return Item(
        key=parent_key,
        attachment_key=attachment_key,
        pdf=pdf,
        title=d.get("title", "") or att["filename"],
        creators=creators,
        date=d.get("date", ""),
        doi=d.get("DOI", ""),
        citekey=d.get("citationKey", ""),
        publication=d.get("publicationTitle", "") or d.get("proceedingsTitle", ""),
        language=d.get("language", "") or "en",
        abstract=d.get("abstractNote", ""),
    )
