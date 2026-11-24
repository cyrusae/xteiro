"""The always-on half of xteiro: one small HTTP server for the device.

  * OPDS catalog (/opds) of the EPUBs `xteiro pull` built from the Zotero tag;
    the X4 browses and downloads them from Settings -> OPDS Servers.
  * CrossPoint Sync (KOSync progress + /api/v1/clippings, sync_version 2):
    "Sync Progress" on the device uploads that book's highlights, which are
    mapped back to the PDF and created in Zotero.
  * Optionally re-pulls the tag every N minutes (--pull-every).

Stdlib only (http.server + sqlite3); state in <data>/cache/sync.sqlite3.
Plain HTTP for a trusted LAN: KOSync sends only an MD5 of the password and OPDS
uses Basic auth. Put it behind a TLS reverse proxy if it leaves the LAN.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import sqlite3
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from . import config, library
from .clippings import Clip, import_clips, provenance_for_doc

LOCK = threading.Lock()
SCHEMA = """
create table if not exists progress (user text, document text, body text, ts integer,
    primary key (user, document));
create table if not exists clippings (user text, document text, id text, revision integer,
    deleted integer, item text, primary key (user, document, id));
create table if not exists meta (k text primary key, v text);
"""
STATUS = {"started": time.time(), "last_pull": None, "last_pull_summary": None, "last_sync": None}


def db() -> sqlite3.Connection:
    path = config.get().cache / "sync.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, check_same_thread=False)
    con.executescript(SCHEMA)
    return con


def next_revision(con) -> int:
    row = con.execute("select v from meta where k='rev'").fetchone()
    rev = int(row[0]) + 1 if row else 1
    con.execute("insert or replace into meta values ('rev', ?)", (str(rev),))
    return rev


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "xteiro/0.2"
    apply = False

    # ------------------------------------------------------------------ helpers
    def log_message(self, fmt, *args):
        log(f"{self.address_string()} {fmt % args}")

    def reply(self, status: int, body=None, ctype="application/json", extra: dict | None = None):
        if body is None:
            data = b""
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = json.dumps(body).encode()
        self.send_response(status)
        if data or ctype != "application/json":
            self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def kosync_user(self) -> str | None:
        """KOSync auth: x-auth-user + x-auth-key (= md5(password))."""
        cfg = config.get()
        u, k = self.headers.get("x-auth-user"), self.headers.get("x-auth-key")
        ok = bool(u) and (not cfg.sync_user or (
            u == cfg.sync_user and k == hashlib.md5((cfg.sync_password or "").encode()).hexdigest()))
        if not ok:
            self.reply(401, {"code": 2001, "message": "Unauthorized"})
            return None
        return u

    def basic_ok(self) -> bool:
        """OPDS auth: HTTP Basic with the same credentials (open if none configured)."""
        cfg = config.get()
        if not cfg.sync_user:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                if u == cfg.sync_user and p == cfg.sync_password:
                    return True
            except Exception:
                pass
        self.reply(401, {"message": "auth required"}, extra={"WWW-Authenticate": 'Basic realm="xteiro"'})
        return False

    # ------------------------------------------------------------------ routes
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/healthcheck", "/healthstatus"):
            return self.reply(200, {"state": "OK"})
        if url.path == "/status":
            return self.reply(200, {**STATUS, "library": len(library.load_state()), "apply": self.apply})
        if url.path == "/users/auth":
            return self.kosync_user() and self.reply(200, {"authorized": "OK"})
        if url.path in ("/opds", "/opds/"):
            return self.basic_ok() and self.opds_feed()
        if m := re.fullmatch(r"/opds/books/([A-Z0-9]{8})\.epub", url.path):
            return self.basic_ok() and self.opds_book(m[1])
        if m := re.fullmatch(r"/syncs/progress/([^/]+)", url.path):
            if not (u := self.kosync_user()):
                return
            with LOCK:
                row = db().execute("select body from progress where user=? and document=?", (u, m[1])).fetchone()
            return self.reply(200, json.loads(row[0])) if row else self.reply(204)
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.kosync_user()):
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
            # registration is fixed by config; acknowledge so the device's "Register" doesn't error
            return self.reply(201, {"username": self.body().get("username", "")})
        self.reply(404, {"message": "not found"})

    def do_PUT(self):
        url = urlparse(self.path)
        if url.path == "/syncs/progress":
            if not (u := self.kosync_user()):
                return
            b = self.body()
            ts = int(time.time())
            b["timestamp"] = ts
            with LOCK:
                con = db()
                con.execute("insert or replace into progress values (?,?,?,?)",
                            (u, b.get("document"), json.dumps(b), ts))
                con.commit()
            return self.reply(200, {"document": b.get("document"), "timestamp": ts})
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.kosync_user()):
                return
            return self.put_clippings(u, m[1], self.body().get("items", []))
        self.reply(404, {"message": "not found"})

    # ------------------------------------------------------------------ clippings
    def put_clippings(self, user: str, document: str, items: list[dict]):
        new: list[Clip] = []
        with LOCK:
            con = db()
            for it in items:
                cid = it.get("id") or hashlib.sha1(json.dumps(it, sort_keys=True).encode()).hexdigest()
                deleted = int(it.get("deleted", 0))
                keep = {k: v for k, v in it.items() if k not in ("revision", "deleted")}
                keep["id"] = cid
                if deleted:  # keep the last known body so other devices can still decode it
                    old = con.execute("select item from clippings where user=? and document=? and id=?",
                                      (user, document, cid)).fetchone()
                    keep = json.loads(old[0]) if old else keep
                con.execute("insert or replace into clippings values (?,?,?,?,?,?)",
                            (user, document, cid, next_revision(con), deleted, json.dumps(keep, ensure_ascii=False)))
                if deleted:
                    log(f"clipping {cid} deleted on device (Zotero annotation left in place)")
                elif "start_offset" in it:
                    new.append(Clip(it["spine"], it["start_offset"], it["end_offset"], it.get("created_at", 0),
                                    cid, it.get("chapter", ""), it.get("text", "")))
            con.commit()
        self.reply(200, {"accepted": len(items)})
        STATUS["last_sync"] = time.time()
        if new:
            prov = provenance_for_doc(document)
            if prov is None:
                log(f"{len(new)} clipping(s) for unknown document {document} (not built by xteiro?)")
            else:
                import_clips(prov, new, self.apply, log=log)

    # ------------------------------------------------------------------ OPDS
    def base_url(self) -> str:
        cfg = config.get()
        return cfg.public_url or f"http://{self.headers.get('Host', 'localhost')}"

    def opds_feed(self):
        state = library.load_state()
        base = self.base_url()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entries = []
        for key, e in sorted(state.items(), key=lambda kv: kv[1].get("built", ""), reverse=True):
            authors = "".join(f"<author><name>{html.escape(a)}</name></author>" for a in e.get("creators", []))
            summary = f"<summary>{html.escape(e['abstract'][:1000])}</summary>" if e.get("abstract") else ""
            entries.append(
                f"<entry><title>{html.escape(e.get('title', key))}</title><id>urn:zotero:{key}</id>"
                f"<updated>{e.get('built', now)}</updated>{authors}{summary}"
                f"<dc:date>{html.escape(e.get('date', ''))}</dc:date>"
                f'<link rel="http://opds-spec.org/acquisition" type="application/epub+zip" '
                f'href="{base}/opds/books/{key}.epub"/></entry>')
        feed = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" '
            'xmlns:opds="http://opds-spec.org/2010/catalog">'
            f"<id>urn:xteiro:library</id><title>Zotero ({html.escape(config.get().tag)})</title>"
            f"<updated>{now}</updated><author><name>xteiro</name></author>"
            f'<link rel="self" href="{base}/opds" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>'
            f'<link rel="start" href="{base}/opds" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/>'
            + "".join(entries) + "</feed>")
        self.reply(200, feed, ctype="application/atom+xml;profile=opds-catalog;kind=acquisition;charset=utf-8")

    def opds_book(self, key: str):
        e = library.load_state().get(key)
        path = config.get().library_dir / e["epub"] if e else None
        if not path or not path.is_file():
            return self.reply(404, {"message": "not in library"})
        data = path.read_bytes()
        self.reply(200, data, ctype="application/epub+zip", extra={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}",
            "Last-Modified": formatdate(path.stat().st_mtime, usegmt=True)})


def puller(every_min: float) -> None:
    while True:
        try:
            STATUS["last_pull_summary"] = library.pull(log=log)
            STATUS["last_pull"] = time.time()
        except Exception as e:  # Zotero unreachable etc.: try again next round
            log(f"pull failed: {e}")
        time.sleep(every_min * 60)


def serve(host: str, port: int, apply: bool, pull_every: float | None) -> None:
    cfg = config.get()
    if cfg.sync_user and not cfg.sync_password:
        raise SystemExit("XTEIRO_SYNC_USER set without XTEIRO_SYNC_PASSWORD")
    Handler.apply = apply
    if pull_every:
        threading.Thread(target=puller, args=(pull_every,), daemon=True).start()
    log(f"xteiro on http://{host}:{port}  data={cfg.data_dir}  zotero={'web' if cfg.web else 'local'}  "
        f"writes={'on' if apply else 'dry run'}  auth={'user ' + cfg.sync_user if cfg.sync_user else 'open'}  "
        f"pull={'every %g min' % pull_every if pull_every else 'off'}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
