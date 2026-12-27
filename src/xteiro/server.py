"""The always-on half of xteiro: one small HTTP server for the device.

  * OPDS catalog (/opds) of the EPUBs `xteiro pull` built from the Zotero tag;
    the X4 browses and downloads them from Settings -> OPDS Servers.
  * CrossPoint Sync (KOSync progress + /api/v1/clippings, sync_version 2):
    "Sync Progress" on the device uploads that book's highlights, which are
    mapped back to the PDF and created in Zotero.
  * Optionally re-pulls the tag every N minutes (--pull-every); opening
    "Refresh from Zotero" in the catalog (/opds/refresh) pulls right away.

Stdlib only (http.server + sqlite3); state in <data>/cache/sync.sqlite3.
Plain HTTP for a trusted LAN: KOSync sends only an MD5 of the password and OPDS
uses Basic auth. Put it behind a TLS reverse proxy if it leaves the LAN.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import closing
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from . import config, library, push, telemetry
from .storage import exclusive
from .zotero import Zotero
from .clippings import Clip, forget_device_clip, import_clips, ledger_lock, provenance_for_doc

ORBIT_PREFIX = "/api/v1/koreader"
LOCK = threading.Lock()
WORK_AVAILABLE = threading.Event()
SCHEMA = """
create table if not exists progress (user text, document text, body text, ts integer,
    primary key (user, document));
create table if not exists clippings (user text, document text, id text, revision integer,
    deleted integer, item text, primary key (user, document, id));
create table if not exists reading_jobs (item text not null, kind text not null, revision integer unique,
    document text not null, percentage real not null, accepted_at integer not null, primary key(item, kind));
create table if not exists receipts (revision integer primary key, state text not null,
    attempts integer not null default 0, retry_at integer not null default 0, error text);
create index if not exists clippings_revision on clippings(revision);
create table if not exists meta (k text primary key, v text);
"""
STATUS = {"started": time.time(), "last_pull": None, "last_pull_summary": None, "last_pull_error": None,
          "pulling": False, "last_sync": None}
NO_BUILD = "no matching EPUB build"
_checked_builds: set | None = None  # build records on disk when unmatched receipts were last looked up
PULLING = threading.Lock()  # one pull at a time in this process (library.pull also locks across processes)


def db() -> sqlite3.Connection:
    path = config.get().cache / "sync.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, check_same_thread=False)
    con.executescript(SCHEMA)
    if not con.execute("select 1 from meta where k='receipt_migration'").fetchone():
        with con:
            # Old rows carry no record of whether --apply was enabled. Require an
            # explicit replay and never infer a historical instruction to delete.
            con.execute("begin immediate")
            if not con.execute("select 1 from meta where k='receipt_migration'").fetchone():
                con.execute("""insert or ignore into receipts(revision,state)
                               select revision,'held' from clippings where deleted=0
                               and substr(id,1,2)!='z-' and json_type(item,'$.start_offset') is not null""")
                con.execute("insert into meta values ('receipt_migration','1')")
    return con


def next_revision(con) -> int:
    return int(con.execute("""insert into meta values ('rev','1') on conflict(k)
                              do update set v=cast(v as integer)+1 returning v""").fetchone()[0])


def log(msg: str, level: str = "info") -> None:
    """Text by default; JSON with trace/span IDs when XTEIRO_LOG_FORMAT=json (the container)."""
    telemetry.emit(msg, level)


def _receipt_kind(con, revision) -> str:
    """progress / finish / clip / delete, for span and metric labels."""
    if row := con.execute("select kind from reading_jobs where revision=?", (revision,)).fetchone():
        return row[0]
    row = con.execute("select deleted from clippings where revision=?", (revision,)).fetchone()
    return "superseded" if row is None else "delete" if row[0] else "clip"


def _clip(item):
    return Clip(item["spine"], item["start_offset"], item["end_offset"], item.get("created_at", 0),
                item["id"], item.get("chapter", ""), item.get("text", ""))


def _queue_reading(con, item, kind, document, percentage, accepted_at):
    if kind == "finish" and con.execute(
        "select 1 from reading_jobs join receipts using(revision) "
        "where item=? and kind='finish' and state='pending'", (item,)
    ).fetchone():
        return  # another 100% upload confirms the same outstanding completion
    revision = next_revision(con)
    con.execute("delete from receipts where revision in "
                "(select revision from reading_jobs where item=? and kind=?)", (item, kind))
    con.execute("insert or replace into reading_jobs values (?,?,?,?,?,?)",
                (item, kind, revision, document, percentage, accepted_at))
    con.execute("insert into receipts(revision,state) values (?,'pending')", (revision,))


class UnknownBook(Exception):
    """A highlight from a book xteiro didn't build, so it has no PDF in Zotero."""


def _recognized_before(con, document) -> bool:
    """Only a book matched to a build gets applied receipts or Zotero-origin clips."""
    return con.execute("select 1 from clippings left join receipts using(revision) "
                       "where document=? and (state='applied' or id like ?) limit 1",
                       (document, push.ID_PREFIX + "%")).fetchone() is not None


def _recheck_unmatched(con):
    """Give receipts with no matching build another look when the build records change
    (and once after startup): a build can be written or copied in after its highlights."""
    global _checked_builds
    cache = config.get().cache
    # Listed before the lookups, so a record landing during them causes another pass.
    records = {(str(p), (st := p.stat()).st_mtime_ns, st.st_size)
               for pattern in ("*/provenance.json", "*/builds/*.json") for p in cache.glob(pattern)}
    if records == _checked_builds:
        return
    for (document,) in con.execute("select distinct document from clippings join receipts using(revision) "
                                   "where state='unmatched'").fetchall():
        try:
            matched = provenance_for_doc(document) is not None
        except Exception:  # unreadable, perhaps half-written: a normal retry will settle or report it
            matched = True
        if matched:
            with con:
                con.execute("""update receipts set state='pending', attempts=0, retry_at=0, error=null
                               where state='unmatched' and revision in
                               (select revision from clippings where document=?)""", (document,))
    with con:
        # Don't wait out the backoff. This also settles what older versions left retrying.
        con.execute("update receipts set retry_at=0 where state='pending' and error=?", (NO_BUILD,))
    _checked_builds = records


def _apply_receipt(con, revision):
    reading = con.execute("select item,kind,percentage,accepted_at from reading_jobs where revision=?",
                          (revision,)).fetchone()
    if reading:
        item, kind, pct, ts = reading
        if kind == "finish":
            library.mark_finished(item, True, log=log, accepted_at=ts)
        else:
            library.record_progress(item, pct, True, log=log, accepted_at=ts)
        return
    row = con.execute("select document,id,deleted,item from clippings where revision=?", (revision,)).fetchone()
    if row is None:  # superseded while the worker was running
        return
    document, cid, deleted, item = row
    prov = provenance_for_doc(document)
    if prov is None:
        # A book recognized before has lost its build record: keep retrying, and alert.
        raise (ValueError if _recognized_before(con, document) else UnknownBook)(NO_BUILD)
    if deleted:
        if config.get().device_deletes != "delete":
            raise ValueError("device deletion disabled by current configuration")
        forget_device_clip(prov, cid, True, log=log, strict=True)
    else:
        import_clips(prov, [_clip(json.loads(item))], True, log=log, strict=True)


def process_receipts():
    """Apply due revisions. Keep network requests outside transactions on the sync database."""
    with exclusive(config.get().cache / ".receipt-worker.lock"), closing(db()) as con:
        _recheck_unmatched(con)
        revisions = con.execute("select revision,attempts from receipts where state='pending' and retry_at<=? "
                                "order by revision", (int(time.time()),)).fetchall()
        for revision, attempts in revisions:
            kind = _receipt_kind(con, revision)
            with telemetry.span("xteiro.receipt", {"xteiro.receipt.revision": revision,
                                                   "xteiro.receipt.kind": kind,
                                                   "xteiro.receipt.attempt": attempts + 1}, root=True) as span:
                try:
                    _apply_receipt(con, revision)
                except UnknownBook as exc:
                    with con:
                        con.execute("update receipts set state='unmatched', attempts=attempts+1, retry_at=0, "
                                    "error=? where revision=?", (str(exc), revision))
                    span.set_attribute("xteiro.receipt.outcome", "unmatched")
                    telemetry.RECEIPTS.add(1, {"kind": kind, "outcome": "unmatched"})
                    log(f"sync receipt {revision}: not a book xteiro built; saved, not sent to Zotero")
                except Exception as exc:
                    delay = min(3600, 30 * 2 ** min(attempts, 7))
                    with con:
                        con.execute("update receipts set error=?, attempts=attempts+1, retry_at=? where revision=?",
                                    (str(exc)[:512], int(time.time()) + delay, revision))
                    span.record_exception(exc)
                    span.set_status(telemetry.Status(telemetry.StatusCode.ERROR, str(exc)[:200]))
                    span.set_attribute("xteiro.receipt.outcome", "retry")
                    telemetry.RECEIPTS.add(1, {"kind": kind, "outcome": "retry"})
                    log(f"pending sync receipt {revision}: {exc}", "warning")
                else:
                    with con:
                        con.execute("update receipts set state='applied', attempts=attempts+1, retry_at=0, "
                                    "error=null where revision=?", (revision,))
                    span.set_attribute("xteiro.receipt.outcome", "applied")
                    telemetry.RECEIPTS.add(1, {"kind": kind, "outcome": "applied"})


def receipt_worker():
    while True:
        WORK_AVAILABLE.clear()
        try:
            process_receipts()
        except Exception as exc:
            log(f"receipt worker: {exc}", "error")
        WORK_AVAILABLE.wait(timeout=30)


def receipts(document=None, apply_held=False):
    with closing(db()) as con:
        if apply_held:
            if not document:
                raise ValueError("specify the document hash to apply held receipts")
            with con:
                con.execute("""update receipts set state='pending', retry_at=0 where state='held'
                               and revision in (select revision from clippings where document=?)""", (document,))
        con.row_factory = sqlite3.Row
        clips = con.execute(
            """select 'clipping' as kind,document,id,deleted,revision,state,attempts,retry_at,error
               from receipts join clippings using(revision)
               where (? is null or document=?)""", (document, document))
        reading = con.execute(
            """select kind,document,item,percentage,accepted_at,revision,state,attempts,retry_at,error
               from receipts join reading_jobs using(revision)
               where (? is null or document=?)""", (document, document))
        return sorted([dict(row) for rows in (clips, reading) for row in rows], key=lambda r: r["revision"])



class Handler(BaseHTTPRequestHandler):
    server_version = "xteiro/0.2"
    apply = False

    # ------------------------------------------------------------------ helpers
    _otel = None  # the current request's telemetry record (status code)

    def send_response(self, code, message=None):
        if self._otel is not None:
            self._otel.status = code
        super().send_response(code, message)

    def _traced(self, handler) -> None:
        """Run one request inside a server span (stdlib http.server has no OTel
        auto-instrumentation)."""
        with telemetry.request(self.command, self.path, self.headers) as self._otel:
            try:
                handler()
            finally:
                self._otel = None

    def do_GET(self):
        self._traced(self._get)

    def do_HEAD(self):
        self._traced(self._get)

    def do_POST(self):
        self._traced(self._post)

    def do_PUT(self):
        self._traced(self._put)

    def log_message(self, fmt, *args):
        # Kubernetes probes hit /healthcheck every few seconds; logging them
        # would bury everything else in Loki (they're untraced for the same reason)
        if urlparse(getattr(self, "path", "") or "").path in telemetry.UNTRACED:
            return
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
    def _url(self):
        """Parsed request path. CrossNext's BookOrbit client (sync on sleep/wake)
        speaks KOSync under /api/v1/koreader; serve it from the same routes."""
        url = urlparse(self.path)
        self.orbit = url.path.startswith(ORBIT_PREFIX + "/")
        return url._replace(path=url.path[len(ORBIT_PREFIX):]) if self.orbit else url

    def _get(self):
        url = self._url()
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path in ("/healthcheck", "/healthstatus"):
            return self.reply(200, {"state": "OK"})
        if url.path == "/status":
            return self.reply(200, {**STATUS, "library": len(library.load_state()), "apply": self.apply})
        if url.path == "/users/auth":
            # BookOrbit accepts the login only if its own username comes back
            return (u := self.kosync_user()) and self.reply(200, {"authorized": "OK", "username": u})
        if url.path.startswith("/opds") and not url.path.startswith("/opds/books/"):
            return self.basic_ok() and self.opds(url.path.rstrip("/") or "/opds", q)
        if m := re.fullmatch(r"/opds/books/([A-Z0-9]{8})\.epub", url.path):
            return self.basic_ok() and self.opds_book(m[1])
        if m := re.fullmatch(r"/syncs/progress/([^/]+)", url.path):
            if not (u := self.kosync_user()):
                return
            with LOCK:
                row = db().execute("select body from progress where user=? and document=?", (u, m[1])).fetchone()
            if row:
                return self.reply(200, json.loads(row[0]))
            # no progress yet: CrossPoint Sync takes 204; BookOrbit only accepts the
            # reference server's empty object (it treats 204 as an error and gives up)
            return self.reply(200, {}) if self.orbit else self.reply(204)
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.kosync_user()):
                return
            cursor, limit = int(q.get("cursor", 0)), max(1, min(int(q.get("limit", 50)), 200))
            if cursor == 0:  # start of a device sync: bring in Zotero-side annotations first
                self.pull_zotero_annotations(u, m[1])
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

    def _post(self):
        if self._url().path == "/users/create":
            # registration is fixed by config; acknowledge so the device's "Register" doesn't error
            return self.reply(201, {"username": self.body().get("username", "")})
        self.reply(404, {"message": "not found"})

    def _put(self):
        url = self._url()
        if url.path == "/syncs/progress":
            if not (u := self.kosync_user()):
                return
            b = self.body()
            ts = int(time.time())
            b["timestamp"] = ts
            document = b.get("document")
            try:
                pct = float(b.get("percentage") or 0)
            except (TypeError, ValueError):
                pct = 0.0
            if not math.isfinite(pct):
                return self.reply(400, {"message": "percentage must be finite"})
            prov = provenance_for_doc(document)
            entry = library.load_state().get(prov["zotero_item"]) if prov and self.apply else None
            with LOCK, closing(db()) as con, con:
                con.execute("insert or replace into progress values (?,?,?,?)",
                            (u, document, json.dumps(b), ts))
                if entry is not None:
                    item = prov["zotero_item"]
                    _queue_reading(con, item, "progress", document, pct, ts)
                    if pct >= 0.999 and not entry.get("finished") and config.get().on_finish != "none":
                        _queue_reading(con, item, "finish", document, pct, ts)
            if self.apply:
                WORK_AVAILABLE.set()
            self.reply(200, {"document": document, "timestamp": ts})
            if prov and not self.apply:
                try:
                    library.record_progress(prov["zotero_item"], pct, self.apply, log=log)
                except Exception as e:
                    log(f"progress update failed for {prov['zotero_item']}: {e}")
                if pct >= 0.999:
                    try:
                        library.mark_finished(prov["zotero_item"], self.apply, log=log)
                    except Exception as e:
                        log(f"finish handling failed for {prov['zotero_item']}: {e}")
            return
        if m := re.fullmatch(r"/api/v1/clippings/([^/]+)", url.path):
            if not (u := self.kosync_user()):
                return
            return self.put_clippings(u, m[1], self.body().get("items", []))
        self.reply(404, {"message": "not found"})

    # ------------------------------------------------------------------ clippings
    def put_clippings(self, user: str, document: str, items: list[dict]):
        new: list[Clip] = []
        gone: list[str] = []
        with LOCK, closing(db()) as con, con:
            for it in items:
                cid = it.get("id") or hashlib.sha1(json.dumps(it, sort_keys=True).encode()).hexdigest()
                deleted = int(it.get("deleted", 0))
                keep = {k: v for k, v in it.items() if k not in ("revision", "deleted")}
                keep["id"] = cid
                if deleted:  # keep the last known body so other devices can still decode it
                    old = con.execute("select item from clippings where user=? and document=? and id=?",
                                      (user, document, cid)).fetchone()
                    keep = json.loads(old[0]) if old else keep
                revision = next_revision(con)
                con.execute("delete from receipts where revision in (select revision from clippings "
                            "where user=? and document=? and id=?)", (user, document, cid))
                con.execute("insert or replace into clippings values (?,?,?,?,?,?)",
                            (user, document, cid, revision, deleted, json.dumps(keep, ensure_ascii=False)))
                eligible = config.get().device_deletes == "delete" if deleted else "start_offset" in it
                if eligible and not cid.startswith(push.ID_PREFIX):
                    con.execute("insert into receipts(revision,state) values (?,?)",
                                (revision, "pending" if self.apply else "held"))
                if deleted:
                    if not cid.startswith(push.ID_PREFIX):
                        gone.append(cid)
                elif cid.startswith(push.ID_PREFIX):
                    pass  # came from Zotero in the first place
                elif "start_offset" in it:
                    new.append(_clip(keep))
        STATUS["last_sync"] = time.time()
        telemetry.CLIPPINGS.add(len(new), {"kind": "highlight"})
        telemetry.CLIPPINGS.add(len(gone), {"kind": "deletion"})
        telemetry.set_attributes(xteiro__clippings__items=len(items), xteiro__clippings__new=len(new),
                                 xteiro__clippings__deleted=len(gone))
        if self.apply:
            WORK_AVAILABLE.set()
            return self.reply(200, {"accepted": len(items)})
        self.reply(200, {"accepted": len(items)})
        prov = provenance_for_doc(document) if (new or gone) else None
        if new:
            if prov is None:
                log(f"{len(new)} clipping(s) for unknown document {document} (not built by xteiro?)")
            else:
                import_clips(prov, new, self.apply, log=log)
        for cid in gone:
            if prov is None or config.get().device_deletes != "delete":
                log(f"clipping {cid} deleted on device (Zotero left as is; XTEIRO_DEVICE_DELETES=keep)")
            else:
                forget_device_clip(prov, cid, self.apply, log=log)

    # ------------------------------------------------------------------ Zotero -> device
    _last_pull: dict[str, float] = {}

    def pull_zotero_annotations(self, user: str, document: str) -> None:
        """Mirror the book's Zotero highlights/underlines into the clipping log as
        'z-<key>' items, so the device downloads them in the same sync. New or
        moved annotations get a new revision; ones deleted in Zotero become
        deletions; ones the device deleted stay deleted."""
        cfg = config.get()
        if not cfg.push_highlights:
            return
        now = time.time()
        if now - self._last_pull.get(document, 0) < 20:  # the device probes then downloads; one fetch per sync
            return
        Handler._last_pull[document] = now
        prov = provenance_for_doc(document)
        if prov is None:
            return
        try:
            with ledger_lock(prov):
                anns = Zotero(cfg).annotations(prov["zotero_attachment"])
                pushes, missed = push.zotero_clips(prov, anns)
        except Exception as e:  # Zotero down: sync the rest, try again next time
            log(f"couldn't read Zotero annotations for {prov['zotero_item']}: {e}")
            return
        want = {p.id: p.item() for p in pushes}
        added = changed = removed = 0
        with LOCK:
            con = db()
            have = {cid: (deleted, json.loads(item)) for cid, deleted, item in con.execute(
                "select id, deleted, item from clippings where user=? and document=? and id like ?",
                (user, document, push.ID_PREFIX + "%"))}
            for cid, item in want.items():
                old = have.get(cid)
                if old is None:
                    added += 1
                elif old[0]:
                    continue  # deleted on the device: respect that
                elif (old[1]["spine"], old[1]["start_offset"], old[1]["end_offset"]) == (
                        item["spine"], item["start_offset"], item["end_offset"]):
                    continue
                else:
                    changed += 1
                    item["created_at"] = old[1].get("created_at", item["created_at"])
                con.execute("insert or replace into clippings values (?,?,?,?,?,?)",
                            (user, document, cid, next_revision(con), 0, json.dumps(item, ensure_ascii=False)))
            for cid, (deleted, item) in have.items():
                if not deleted and cid not in want and cid[len(push.ID_PREFIX):] not in {a["key"] for a in missed}:
                    removed += 1
                    con.execute("insert or replace into clippings values (?,?,?,?,?,?)",
                                (user, document, cid, next_revision(con), 1, json.dumps(item, ensure_ascii=False)))
            con.commit()
        if added or changed or removed or missed:
            log(f"Zotero -> device {prov['zotero_item']}: +{added} ~{changed} -{removed}"
                + (f"; {len(missed)} not in the EPUB text (figures/tables/equations)" if missed else ""))

    # ------------------------------------------------------------------ OPDS
    # /opds                     navigation: New, By collection, All (+ search)
    # /opds/new                 added/rebuilt in the last NEW_DAYS days, unfinished
    # /opds/all                 everything, A-Z
    # /opds/collections         one entry per Zotero collection
    # /opds/collection/<name>   books in that collection
    # /opds/search?q=           title/author/collection/abstract match
    # /opds/refresh             start a Zotero pull in the background, report status
    # Every book list is paged (PAGE_SIZE per page, rel=next/previous).
    PAGE_SIZE = 20
    NEW_DAYS = 14
    NAV = "application/atom+xml;profile=opds-catalog;kind=navigation"
    ACQ = "application/atom+xml;profile=opds-catalog;kind=acquisition"

    def base_url(self) -> str:
        cfg = config.get()
        return cfg.public_url or f"http://{self.headers.get('Host', 'localhost')}"

    def opds(self, path: str, q: dict):
        books = library.load_state()
        page = max(1, int(q.get("page", 1) or 1))
        if path == "/opds":
            return self.nav_feed("urn:xteiro:root", f"Zotero", [
                ("New", "/opds/new", f"Added in the last {self.NEW_DAYS} days"),
                ("By collection", "/opds/collections", "Grouped by Zotero collection"),
                ("All", "/opds/all", f"{len(books)} papers, A-Z"),
                ("Refresh from Zotero", "/opds/refresh", self.pull_status()),
            ], self_path="/opds")
        if path == "/opds/refresh":
            started = self.command == "GET" and start_pull()
            if started:
                log("pull requested from the catalog")
            msg = "Pull started" if started else "Pull already running" if STATUS["pulling"] else "Pull not started"
            return self.nav_feed("urn:xteiro:refresh", "Refresh from Zotero", [
                (msg, "/opds/new", "New papers appear under New once built; "
                                   "reopen this page to check progress. " + self.pull_status()),
                ("Back to catalog", "/opds", ""),
            ], self_path="/opds/refresh")
        if path == "/opds/search.xml":
            base = self.base_url()
            return self.reply(200, (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
                "<ShortName>xteiro</ShortName><Description>Search Zotero papers</Description>"
                f'<Url type="{self.ACQ}" template="{base}/opds/search?q={{searchTerms}}"/>'
                "</OpenSearchDescription>"), ctype="application/opensearchdescription+xml")
        if path == "/opds/new":
            cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - self.NEW_DAYS * 86400))
            fresh = {k: e for k, e in books.items()
                     if not e.get("finished") and (e.get("added") or e.get("built", "")) >= cutoff}
            if not fresh:  # nothing recent: show the latest few instead of an empty list
                fresh = dict(sorted(books.items(), key=lambda kv: kv[1].get("added") or kv[1].get("built", ""),
                                    reverse=True)[: self.PAGE_SIZE])
            order = sorted(fresh, key=lambda k: fresh[k].get("added") or fresh[k].get("built", ""), reverse=True)
            return self.book_feed("urn:xteiro:new", "New", order, books, page, "/opds/new")
        if path == "/opds/all":
            order = sorted(books, key=lambda k: books[k].get("title", "").lower())
            return self.book_feed("urn:xteiro:all", "All", order, books, page, "/opds/all")
        if path == "/opds/collections":
            counts: dict[str, int] = {}
            for e in books.values():
                for c in e.get("collections") or ["(no collection)"]:
                    counts[c] = counts.get(c, 0) + 1
            entries = [(f"{c} ({n})", f"/opds/collection/{quote(c, safe='')}", "")
                       for c, n in sorted(counts.items(), key=lambda kv: kv[0].lower())]
            return self.nav_feed("urn:xteiro:collections", "By collection", entries, self_path="/opds/collections")
        if path.startswith("/opds/collection/"):
            from urllib.parse import unquote

            name = unquote(path[len("/opds/collection/"):])
            keys = [k for k, e in books.items() if name in (e.get("collections") or ["(no collection)"])]
            keys.sort(key=lambda k: books[k].get("title", "").lower())
            return self.book_feed(f"urn:xteiro:collection:{quote(name)}", name, keys, books, page,
                                  f"/opds/collection/{quote(name, safe='')}")
        if path == "/opds/search":
            terms = [t for t in q.get("q", "").lower().split() if t]

            def hay(e):
                return " ".join([e.get("title", ""), " ".join(e.get("creators", [])),
                                 " ".join(e.get("collections", [])), e.get("date", ""),
                                 e.get("abstract", "")]).lower()

            hits = [k for k, e in books.items() if terms and all(t in hay(e) for t in terms)]
            # title/author matches first
            hits.sort(key=lambda k: (not all(t in (books[k].get("title", "") + " ".join(books[k].get("creators", []))).lower()
                                             for t in terms), books[k].get("title", "").lower()))
            return self.book_feed("urn:xteiro:search", f"Search: {q.get('q', '')}", hits, books, page,
                                  "/opds/search?q=" + quote(q.get("q", "")))
        return self.reply(404, {"message": "not found"})

    @staticmethod
    def pull_status() -> str:
        if STATUS["pulling"]:
            return "Pulling now..."
        if STATUS["last_pull_error"]:
            return f"Last pull failed: {STATUS['last_pull_error'][:80]}"
        if not STATUS["last_pull"]:
            return "Not pulled since the server started"
        mins = int((time.time() - STATUS["last_pull"]) // 60)
        ago = "just now" if mins < 1 else f"{mins} min ago" if mins < 120 else f"{mins // 60} h ago"
        summ = STATUS["last_pull_summary"] or {}
        counts = ", ".join(f"{len(v)} {k}" for k, v in summ.items() if v and k != "unchanged")
        return f"Last pulled {ago}" + (f" ({counts})" if counts else "")

    def _feed(self, fid: str, title: str, kind: str, self_path: str, entries: list[str], extra_links: str = "") -> None:
        base = self.base_url()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        feed = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/" '
            'xmlns:opds="http://opds-spec.org/2010/catalog" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
            f"<id>{html.escape(fid)}</id><title>{html.escape(title)}</title><updated>{now}</updated>"
            "<author><name>xteiro</name></author>"
            f'<link rel="self" href="{base}{html.escape(self_path)}" type="{kind}"/>'
            f'<link rel="start" href="{base}/opds" type="{self.NAV}"/>'
            f'<link rel="search" href="{base}/opds/search.xml" type="application/opensearchdescription+xml"/>'
            + extra_links + "".join(entries) + "</feed>")
        self.reply(200, feed, ctype=f"{kind};charset=utf-8")

    def nav_feed(self, fid: str, title: str, items: list[tuple[str, str, str]], self_path: str):
        base = self.base_url()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        entries = [
            f"<entry><title>{html.escape(t)}</title><id>{html.escape(fid + ':' + href)}</id><updated>{now}</updated>"
            + (f"<content type=\"text\">{html.escape(desc)}</content>" if desc else "")
            + f'<link rel="subsection" href="{base}{html.escape(href)}" type="{self.ACQ}"/></entry>'
            for t, href, desc in items]
        self._feed(fid, title, self.NAV, self_path, entries)

    def book_feed(self, fid: str, title: str, keys: list[str], books: dict, page: int, path: str):
        base = self.base_url()
        pages = max(1, -(-len(keys) // self.PAGE_SIZE))
        page = min(page, pages)
        chunk = keys[(page - 1) * self.PAGE_SIZE: page * self.PAGE_SIZE]
        sep = "&" if "?" in path else "?"
        links = f'<opensearch:totalResults>{len(keys)}</opensearch:totalResults>'
        links += f'<opensearch:itemsPerPage>{self.PAGE_SIZE}</opensearch:itemsPerPage>'
        if page > 1:
            links += f'<link rel="previous" href="{base}{html.escape(path + sep)}page={page - 1}" type="{self.ACQ}"/>'
            links += f'<link rel="first" href="{base}{html.escape(path)}" type="{self.ACQ}"/>'
        if page < pages:
            links += f'<link rel="next" href="{base}{html.escape(path + sep)}page={page + 1}" type="{self.ACQ}"/>'
            links += f'<link rel="last" href="{base}{html.escape(path + sep)}page={pages}" type="{self.ACQ}"/>'
        entries = []
        for key in chunk:
            e = books[key]
            authors = "".join(f"<author><name>{html.escape(a)}</name></author>" for a in e.get("creators", []))
            bits = [", ".join(e.get("collections", [])), e.get("date", "")[:4]]
            if e.get("finished"):
                bits.insert(0, "finished")
            elif e.get("progress"):
                bits.insert(0, f"{round(e['progress'] * 100)}% read")
            elif e.get("read_before"):
                bits.insert(0, "read before")
            summary = " · ".join(b for b in bits if b)
            if e.get("abstract"):
                summary += ("\n\n" if summary else "") + e["abstract"][:800]
            entries.append(
                f"<entry><title>{html.escape(e.get('title', key))}</title><id>urn:zotero:{key}</id>"
                f"<updated>{e.get('built', '')}</updated>{authors}"
                + (f"<summary>{html.escape(summary)}</summary>" if summary else "")
                + f"<dc:issued>{html.escape(e.get('date', ''))}</dc:issued>"
                f'<link rel="http://opds-spec.org/acquisition" type="application/epub+zip" '
                f'href="{base}/opds/books/{key}.epub"/></entry>')
        self._feed(fid, title + (f" ({page}/{pages})" if pages > 1 else ""), self.ACQ, path, entries, links)

    def opds_book(self, key: str):
        e = library.load_state().get(key)
        path = config.get().library_dir / e["epub"] if e else None
        if not path or not path.is_file():
            return self.reply(404, {"message": "not in library"})
        data = path.read_bytes()
        self.reply(200, data, ctype="application/epub+zip", extra={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}",
            "Last-Modified": formatdate(path.stat().st_mtime, usegmt=True)})


def run_pull(trigger: str = "timer") -> bool:
    """Pull the tag/collection now; False if a pull is already running here.
    trigger (timer / refresh) labels the span and duration metric."""
    if not PULLING.acquire(blocking=False):
        return False
    STATUS["pulling"] = True
    start, outcome = time.perf_counter(), "ok"
    # A new trace per pull, linked to the request that asked for it if any.
    with telemetry.span("xteiro.pull", {"xteiro.pull.trigger": trigger}, root=True) as span:
        try:
            summary = STATUS["last_pull_summary"] = library.pull(log=log)
            STATUS["last_pull"], STATUS["last_pull_error"] = time.time(), None
            for result, keys in (summary or {}).items():
                span.set_attribute(f"xteiro.pull.{result}", len(keys))
                telemetry.PULL_ITEMS.add(len(keys), {"result": result})
        except Exception as e:  # Zotero unreachable etc.: try again next round
            outcome = "error"
            STATUS["last_pull_error"] = str(e)
            span.record_exception(e)
            span.set_status(telemetry.Status(telemetry.StatusCode.ERROR, str(e)[:200]))
            log(f"pull failed: {e}", "error")
        finally:
            STATUS["pulling"] = False
            PULLING.release()
            telemetry.PULL_SECONDS.record(time.perf_counter() - start, {"trigger": trigger, "outcome": outcome})
    return True


def start_pull() -> bool:
    """Kick off a pull in the background; False if one is already running."""
    if PULLING.locked():
        return False
    threading.Thread(target=telemetry.carry(run_pull), args=("refresh",), daemon=True).start()
    return True


def puller(every_min: float) -> None:
    while True:
        run_pull()
        time.sleep(every_min * 60)


def _receipt_counts() -> dict:
    with closing(db()) as con:
        counts = {state: n for state, n in con.execute("select state, count(*) from receipts group by state")}
        counts["retrying"] = con.execute(
            "select count(*) from receipts where state='pending' and attempts>0").fetchone()[0]
    return {k: counts.get(k, 0) for k in ("pending", "retrying", "held", "applied", "unmatched")}


def register_gauges() -> None:
    """Gauges read at each metric export (every 60 s by default). The pull timestamp
    is the liveness signal: alert when it is much older than --pull-every."""
    telemetry.gauge("xteiro.pull.last_success", lambda: STATUS["last_pull"], unit="s",
                    description="Unix time of the last successful pull")
    telemetry.gauge("xteiro.library.books", lambda: len(library.load_state()), unit="{book}",
                    description="Books in the catalog")
    telemetry.gauge("xteiro.receipts", _receipt_counts, unit="{receipt}",
                    description="Sync receipts by state; retrying = pending after a failed attempt, "
                                "unmatched = not from a book xteiro built")


def serve(host: str, port: int, apply: bool, pull_every: float | None) -> None:
    cfg = config.get()
    if cfg.sync_user and not cfg.sync_password:
        raise SystemExit("XTEIRO_SYNC_USER set without XTEIRO_SYNC_PASSWORD")
    httpd = ThreadingHTTPServer((host, port), Handler)
    Handler.apply = apply
    register_gauges()
    if apply:
        threading.Thread(target=receipt_worker, daemon=True).start()
    if pull_every:
        threading.Thread(target=puller, args=(pull_every,), daemon=True).start()
    log(f"xteiro on http://{host}:{port}  data={cfg.data_dir}  zotero={'web' if cfg.web else 'local'}  "
        f"writes={'on' if apply else 'dry run'}  auth={'user ' + cfg.sync_user if cfg.sync_user else 'open'}  "
        f"pull={'every %g min' % pull_every if pull_every else 'off'}")
    with httpd:
        httpd.serve_forever()
