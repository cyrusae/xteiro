"""Zotero access: the desktop's local API on a laptop, the Web API on a server.

Both speak the same JSON (the local API mirrors api.zotero.org), so reads share
code. Writes differ: the local API is read-only, so locally highlights are
created with `zotero-cli` (which places them by searching the page's text);
the Web API takes the exact rectangles we computed.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pymupdf

from . import config, telemetry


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
    attachment_md5: str = ""  # Zotero's hash of the stored file (changes when the PDF does)

    @property
    def short_author(self) -> str:
        """Author string used in the EPUB filename."""
        if not self.creators:
            return "Unknown"
        last = self.creators[0].split()[-1]
        return last if len(self.creators) == 1 else f"{last} et al."


class Zotero:
    def __init__(self, cfg: config.Config | None = None):
        self.cfg = cfg or config.get()
        if self.cfg.web:
            self.base = f"https://api.zotero.org/users/{self.cfg.zotero_user_id}"
            headers = {"Authorization": f"Bearer {self.cfg.zotero_api_key}", "Zotero-API-Version": "3"}
        else:
            self.base = f"{self.cfg.zotero_local_url}/api/users/0"
            headers = {"Zotero-API-Version": "3"}
        self.http = httpx.Client(headers=headers, timeout=30, follow_redirects=True)

    # ------------------------------------------------------------------ reads
    def get(self, path: str, **params) -> list | dict:
        """GET with transparent paging for list endpoints."""
        out: list = []
        start, limit = 0, 100
        while True:
            r = self.http.get(f"{self.base}/{path}", params={**params, "start": start, "limit": limit})
            if r.status_code == 404:
                raise KeyError(path)
            r.raise_for_status()
            data = r.json()
            if not isinstance(data, list):
                return data
            out += data
            total = int(r.headers.get("Total-Results", len(out)))
            if len(data) < limit or len(out) >= total:
                return out
            start += limit

    def tagged_items(self, tag: str) -> list[dict]:
        """Top-level items carrying `tag` (attachments/notes excluded)."""
        return [i for i in self.get("items/top", tag=tag) if i["data"]["itemType"] not in ("attachment", "note")]

    def collections(self) -> list[dict]:
        """[{key, name, parent}] for every collection in the library."""
        return [{"key": c["key"], "name": c["data"]["name"], "parent": c["data"].get("parentCollection") or None}
                for c in self.get("collections")]

    def find_collection(self, name_or_key: str) -> dict:
        cols = self.collections()
        hit = [c for c in cols if name_or_key in (c["key"], c["name"])]
        if not hit:
            raise SystemExit(f"no Zotero collection named or keyed {name_or_key!r}")
        if len(hit) > 1:
            raise SystemExit(f"collection name {name_or_key!r} is ambiguous; use its key: "
                             + ", ".join(c["key"] for c in hit))
        return hit[0]

    def collection_items(self, key: str, recursive: bool = True) -> list[dict]:
        """Top-level items in a collection (and its subcollections)."""
        keys = [key]
        if recursive:
            cols = self.collections()
            i = 0
            while i < len(keys):
                keys += [c["key"] for c in cols if c["parent"] == keys[i]]
                i += 1
        seen, out = set(), []
        for k in keys:
            for it in self.get(f"collections/{k}/items/top"):
                if it["key"] not in seen and it["data"]["itemType"] not in ("attachment", "note"):
                    seen.add(it["key"])
                    out.append(it)
        return out

    def pdf_attachment(self, parent_key: str) -> dict | None:
        kids = [c["data"] for c in self.get(f"items/{parent_key}/children")]
        pdfs = [c for c in kids if c.get("itemType") == "attachment" and c.get("contentType") == "application/pdf"]
        pdfs.sort(key=lambda c: c.get("linkMode") != "imported_file")  # stored files first
        return pdfs[0] if pdfs else None

    def fetch_pdf(self, att: dict) -> Path:
        """Path to the attachment's PDF: the local storage copy if this machine has
        one, else download it (Web API file endpoint) into the data dir."""
        local = self.cfg.zotero_storage / att["key"] / att.get("filename", "")
        if att.get("filename") and local.is_file():
            if not self.cfg.web or not att.get("md5") or file_md5(local) == att["md5"]:
                return local
        dest = self.cfg.pdfs / f"{att['key']}.pdf"
        if dest.exists() and att.get("md5") and file_md5(dest) == att["md5"]:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = self.http.get(f"{self.base}/items/{att['key']}/file")
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            raise RuntimeError(f"can't fetch PDF for {att['key']} (HTTP {r.status_code}); "
                               "is the file synced to Zotero storage, or is ZOTERO_STORAGE mounted?")
        dest.write_bytes(r.content)
        return dest

    def load(self, attachment_key: str) -> Item:
        att = self.get(f"items/{attachment_key}")["data"]
        parent_key = att.get("parentItem")
        if not parent_key:
            raise SystemExit(f"{attachment_key} has no parent item")
        d = self.get(f"items/{parent_key}")["data"]
        creators = [
            " ".join(x for x in (c.get("firstName", ""), c.get("lastName", "")) if x) or c.get("name", "")
            for c in d.get("creators", [])
            if c.get("creatorType") in ("author", "editor")
        ]
        return Item(
            key=parent_key,
            attachment_key=attachment_key,
            pdf=self.fetch_pdf(att),
            title=d.get("title", "") or att.get("filename", attachment_key),
            creators=creators,
            date=d.get("date", ""),
            doi=d.get("DOI", ""),
            citekey=d.get("citationKey", "") or _extra_citekey(d.get("extra", "")),
            publication=d.get("publicationTitle", "") or d.get("proceedingsTitle", "") or d.get("bookTitle", ""),
            language=d.get("language", "") or "en",
            abstract=d.get("abstractNote", ""),
            attachment_md5=att.get("md5", "") or "",
        )

    def annotations(self, attachment_key: str) -> list[dict]:
        """Text annotations on a PDF attachment: [{key, type, text, comment, color,
        page_index, rects (PDF user space), modified}]. Works on both APIs."""
        out = []
        for a in self.get(f"items/{attachment_key}/children", itemType="annotation"):
            d = a["data"]
            if d.get("annotationType") not in ("highlight", "underline"):
                continue
            try:
                pos = json.loads(d.get("annotationPosition") or "{}")
            except ValueError:
                continue
            if "pageIndex" not in pos or not pos.get("rects"):
                continue
            out.append({"key": d["key"], "type": d["annotationType"], "text": d.get("annotationText") or "",
                        "comment": d.get("annotationComment") or "", "color": d.get("annotationColor") or "",
                        "page_index": pos["pageIndex"], "rects": pos["rects"],
                        "modified": d.get("dateModified", ""), "tags": [t["tag"] for t in d.get("tags", [])]})
        return out

    def highlights(self, attachment_key: str) -> list[dict]:
        """[{key, page (1-based), text}] for highlights on the attachment."""
        return [{"key": a["key"], "page": a["page_index"] + 1, "text": a["text"]}
                for a in self.annotations(attachment_key) if a["type"] == "highlight"]

    # ------------------------------------------------------------------ writes
    def delete_annotation(self, key: str) -> None:
        if self.cfg.web:
            try:
                ver = self.get(f"items/{key}")["version"]
            except KeyError:
                return  # already gone
            r = self.http.delete(f"{self.base}/items/{key}", headers={"If-Unmodified-Since-Version": str(ver)})
            if r.status_code not in (204, 404):
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:200]}")
            return
        p = subprocess.run(["zotero-cli", "delete", "annotation", key], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError((p.stdout or p.stderr).strip()[:300])

    def set_extra_field(self, item_key: str, field: str, value: str) -> None:
        """Set one 'Field: value' line in the item's Extra (other lines untouched)."""
        if self.cfg.web:
            d = self.get(f"items/{item_key}")["data"]
            lines = [ln for ln in (d.get("extra") or "").splitlines() if not ln.lower().startswith(field.lower() + ":")]
            lines.append(f"{field}: {value}")
            r = self.http.patch(f"{self.base}/items/{item_key}", json={"extra": "\n".join(lines)},
                                headers={"If-Unmodified-Since-Version": str(d["version"])})
            if r.status_code not in (200, 204):
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:200]}")
            return
        p = subprocess.run(["zotero-cli", "batch", "--item-keys", item_key, "--set", json.dumps({field: value})],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError((p.stdout or p.stderr).strip()[:300])

    def retag(self, item_key: str, add: list[str] = (), remove: list[str] = (),
              remove_from: list[str] = ()) -> None:
        """Add/remove tags and leave collections (by key) on a top-level item."""
        if self.cfg.web:
            d = self.get(f"items/{item_key}")["data"]
            tags = [t for t in d.get("tags", []) if t["tag"] not in remove]
            tags += [{"tag": t} for t in add if t not in {x["tag"] for x in tags}]
            cols = [c for c in d.get("collections", []) if c not in remove_from]
            r = self.http.patch(f"{self.base}/items/{item_key}", json={"tags": tags, "collections": cols},
                                headers={"If-Unmodified-Since-Version": str(d["version"])})
            if r.status_code not in (200, 204):
                raise RuntimeError(f"Zotero update of {item_key} failed: HTTP {r.status_code} {r.text[:200]}")
            return
        cmds = []
        if add or remove:
            cmds.append(["zotero-cli", "batch", "--item-keys", item_key]
                        + (["--add-tags", json.dumps(list(add))] if add else [])
                        + (["--remove-tags", json.dumps(list(remove))] if remove else []))
        for c in remove_from:
            cmds.append(["zotero-cli", "collections", "manage", "--item-keys", item_key, "--remove-from", c])
        for cmd in cmds:
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0:
                raise RuntimeError((p.stdout or p.stderr).strip()[:300])

    def create_highlight(self, attachment_key: str, page_index: int, rects: list[list[float]], text: str,
                         sort_index: str, color: str | None = None) -> str:
        """Create a highlight; returns its key. `rects` are in PDF user space
        (origin bottom-left), as Zotero stores them."""
        tag = self.cfg.annotation_tag
        color = color or self.cfg.highlight_color
        if self.cfg.web:
            body = [{
                "itemType": "annotation", "parentItem": attachment_key, "annotationType": "highlight",
                "annotationText": text, "annotationComment": "", "annotationColor": color,
                "annotationPageLabel": str(page_index + 1), "annotationSortIndex": sort_index,
                "annotationPosition": json.dumps({"pageIndex": page_index,
                                                  "rects": [[round(v, 3) for v in r] for r in rects]}),
                "tags": [{"tag": tag}],
            }]
            r = self.http.post(f"{self.base}/items", json=body)
            r.raise_for_status()
            res = r.json()
            if res.get("failed"):
                raise RuntimeError(f"Zotero rejected highlight: {res['failed']}")
            return res["successful"]["0"]["key"]
        # local: the desktop API is read-only; zotero-cli places by text on the page
        cmd = ["zotero-cli", "--json", "annotations", "create", "--attachment-key", attachment_key,
               "--page", str(page_index + 1), "--text", text, "--tags", tag, "--color", color]
        p = subprocess.run(cmd, capture_output=True, text=True)
        m = re.search(r"Annotation Key:\W*([A-Z0-9]{8})", p.stdout)
        if p.returncode != 0 or not m:
            raise RuntimeError((p.stdout or p.stderr).strip()[:300])
        return m.group(1)


def source_pdf(prov: dict, z: Zotero) -> bytes:
    """Bytes of the PDF a build was made from. The path recorded in provenance is
    only valid on the machine that built it (books built on a laptop, then served
    from the homelab), so also try this machine's Zotero storage copy, the download
    cache, and finally the Web API. A candidate is taken only if it matches the
    build's fingerprint; if none does, the first one found is returned and the
    caller's fingerprint check reports the change."""
    cfg = config.get()
    expected = prov.get("source_md5") or prov.get("attachment_md5")
    att = prov["zotero_attachment"]
    recorded = Path(prov["pdf"])
    first = None
    candidates = {}  # path -> where it came from (first label wins when paths coincide)
    for label, p in (("recorded", recorded), ("zotero_storage", cfg.zotero_storage / att / recorded.name),
                     ("download_cache", cfg.pdfs / f"{att}.pdf")):
        candidates.setdefault(p, label)
    for p, label in candidates.items():
        if p.is_file():
            data = p.read_bytes()
            if not expected or hashlib.md5(data).hexdigest() == expected:
                telemetry.event("xteiro.source_pdf", source=label, fingerprint="match" if expected else "unchecked")
                return data
            first = first if first is not None else (label, data)
    if first is not None:
        telemetry.event("xteiro.source_pdf", source=first[0], fingerprint="mismatch")
        return first[1]
    telemetry.event("xteiro.source_pdf", source="web_api")
    return z.fetch_pdf(z.get(f"items/{att}")["data"]).read_bytes()


def open_revision(prov: dict, z: Zotero) -> pymupdf.Document:
    """Open the exact PDF snapshot whose coordinates the EPUB records."""
    expected = prov.get("source_md5") or prov.get("attachment_md5")
    if not expected:
        raise ValueError("build has no PDF fingerprint; review the original PDF before importing")
    data = source_pdf(prov, z)
    if hashlib.md5(data).hexdigest() != expected:
        raise ValueError("source PDF has changed since this EPUB was built")
    target = z.get(f"items/{prov['zotero_attachment']}")["data"]
    current = target.get("md5")
    if not config.get().web:
        current = file_md5(z.fetch_pdf(target))
    if current != expected:
        raise ValueError("current Zotero attachment differs from the PDF used for this EPUB")
    return pymupdf.open(stream=data, filetype="pdf")


def file_md5(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "md5").hexdigest()


def _extra_citekey(extra: str) -> str:
    m = re.search(r"^Citation Key:\s*(\S+)", extra or "", re.M)
    return m.group(1) if m else ""


def load(attachment_key: str) -> Item:
    """Backwards-compatible helper."""
    return Zotero().load(attachment_key)
