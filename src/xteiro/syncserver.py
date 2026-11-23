"""Local CrossPoint-Sync-compatible server: reading progress + clipping sync.

The X4 (CrossNext) syncs over Wi-Fi with a KOSync server; with **Sync Clippings**
enabled it also uploads/downloads highlights via `/api/v1/clippings/<doc>`
(src/clippings/ClippingSync.cpp). Every highlight that arrives is mapped back to
the PDF through the book's provenance and, with --apply, created in Zotero.

Usage:
  uv run python -m xteiro.syncserver [--host 0.0.0.0] [--port 8722] [--apply]

Device setup (Settings -> KOReader/CrossPoint Sync):
  server URL  http://<this-mac>.local:8722     username/password: XTEIRO_SYNC_USER / XTEIRO_SYNC_PASSWORD
  server type "Other", Sync Clippings: on      (from .env; any credentials accepted if unset)
Then "Sync Progress" from the reader menu uploads that book's highlights.

State lives in cache/sync.sqlite3. Plain HTTP on a trusted LAN only: KOSync sends
an MD5 of the password, which is not real protection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .clippings import CACHE, Clip, import_clips
from .ocr import load_dotenv

DB = CACHE / "sync.sqlite3"
LOCK = threading.Lock()

SCHEMA = """
create table if not exists progress (user text, document text, body text, ts integer,
    primary key (user, document));
create table if not exists clippings (user text, document text, id text, revision integer,
    deleted integer, item text, primary key (user, document, id));
create table if not exists meta (k text primary key, v text);
"""


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB, check_same_thread=False)
    con.executescript(SCHEMA)
    return con


def next_revision(con) -> int:
    row = con.execute("select v from meta where k='rev'").fetchone()
    rev = int(row[0]) + 1 if row else 1
    con.execute("insert or replace into meta values ('rev', ?)", (str(rev),))
    return rev


def provenance_for(document: str) -> dict | None:
    for p in CACHE.glob("*/provenance.json"):
        prov = json.loads(p.read_text())
        if document in (prov.get("koreader_hash"), prov.get("filename_hash")):
            return prov
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "xteiro-sync/0.1"
    apply = False
    user = pwd_md5 = None

    # ------------------------------------------------------------------ helpers
    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    def reply(self, status: int, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def authed(self) -> str | None:
        u, k = self.headers.get("x-auth-user"), self.headers.get("x-auth-key")
        if not u:
            self.reply(401, {"code": 2001, "message": "Unauthorized"})
            return None
        if self.user and (u != self.user or k != self.pwd_md5):
            self.reply(401, {"code": 2001, "message": "Unauthorized"})
            return None
        return u

    # ------------------------------------------------------------------ routes
    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/healthcheck", "/healthstatus"):
            return self.reply(200, {"state": "OK"})
        if url.path == "/users/auth":
            return self.authed() and self.reply(200, {"authorized": "OK"})
        if m := re.fullmatch(r"/syncs/progress/([^/]+)", url.path):
            if not (u := self.authed()):
                return
            with LOCK:
                row = db().execute("select body from progress where user=? and document=?", (u, m[1])).fetchone()
            return self.reply(200, json.loads(row[0])) if row else self.reply(204)
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.authed()):
                return
            cursor, limit = int(q.get("cursor", 0)), max(1, min(int(q.get("limit", 50)), 200))
            with LOCK:
                rows = db().execute(
                    "select revision, deleted, item from clippings where user=? and document=? and revision>? "
                    "order by revision limit ?", (u, m[1], cursor, limit + 1)).fetchall()
            more = len(rows) > limit
            rows = rows[:limit]
            items = []
            for rev, deleted, item in rows:
                it = json.loads(item)
                it.update(revision=rev, deleted=deleted)
                items.append(it)
            return self.reply(200, {"sync_version": 2, "cursor": rows[-1][0] if rows else cursor,
                                    "more": more, "items": items})
        self.reply(404, {"message": "not found"})

    def do_POST(self):
        if urlparse(self.path).path == "/users/create":
            b = self.body()
            return self.reply(201, {"username": b.get("username", "")})
        self.reply(404, {"message": "not found"})

    def do_PUT(self):
        url = urlparse(self.path)
        if url.path == "/syncs/progress":
            if not (u := self.authed()):
                return
            b = self.body()
            ts = int(time.time())
            b["timestamp"] = ts
            with LOCK:
                con = db()
                con.execute("insert or replace into progress values (?,?,?,?)", (u, b.get("document"), json.dumps(b), ts))
                con.commit()
            return self.reply(200, {"document": b.get("document"), "timestamp": ts})
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.authed()):
                return
            document = m[1]
            items = self.body().get("items", [])
            new: list[Clip] = []
            with LOCK:
                con = db()
                for it in items:
                    cid = it.get("id") or hashlib.sha1(json.dumps(it, sort_keys=True).encode()).hexdigest()
                    deleted = int(it.get("deleted", 0))
                    keep = {k: v for k, v in it.items() if k not in ("revision", "deleted")}
                    keep["id"] = cid
                    if deleted:
                        old = con.execute("select item from clippings where user=? and document=? and id=?",
                                          (u, document, cid)).fetchone()
                        keep = json.loads(old[0]) if old else keep
                    con.execute("insert or replace into clippings values (?,?,?,?,?,?)",
                                (u, document, cid, next_revision(con), deleted, json.dumps(keep, ensure_ascii=False)))
                    if not deleted and "start_offset" in it:
                        new.append(Clip(it["spine"], it["start_offset"], it["end_offset"], it.get("created_at", 0),
                                        cid, it.get("chapter", ""), it.get("text", "")))
                    elif deleted:
                        print(f"  clipping {cid} deleted on device (Zotero annotation left in place)", flush=True)
                con.commit()
            self.reply(200, {"accepted": len(items)})
            if new:
                prov = provenance_for(document)
                if prov is None:
                    print(f"  {len(new)} clipping(s) for unknown document {document}; build its EPUB first", flush=True)
                else:
                    import_clips(prov, new, self.apply, log=lambda s: print(s, flush=True))
            return
        self.reply(404, {"message": "not found"})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8722)
    ap.add_argument("--apply", action="store_true", help="create Zotero highlights as clippings arrive")
    a = ap.parse_args()
    load_dotenv()
    CACHE.mkdir(exist_ok=True)
    Handler.apply = a.apply
    Handler.user = os.environ.get("XTEIRO_SYNC_USER") or None
    pw = os.environ.get("XTEIRO_SYNC_PASSWORD")
    Handler.pwd_md5 = hashlib.md5(pw.encode()).hexdigest() if pw else None
    if Handler.user and not pw:
        raise SystemExit("XTEIRO_SYNC_USER set without XTEIRO_SYNC_PASSWORD")
    print(f"xteiro sync on http://{a.host}:{a.port}  (zotero writes: {'on' if a.apply else 'dry run'}; "
          f"auth: {'user ' + Handler.user if Handler.user else 'any credentials'})", flush=True)
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
