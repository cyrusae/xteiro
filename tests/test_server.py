"""The device-facing HTTP server: KOSync progress, clipping sync, OPDS, finish hook.
Runs a real server on a free port with an isolated data dir; Zotero is never called
(import/finish hooks are replaced with recorders)."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.error
import urllib.request
import xml.dom.minidom
from http.server import ThreadingHTTPServer

import pytest

DOC = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def srv(data_dir, monkeypatch):
    from xteiro import config, library, server

    calls = {"import": [], "finished": []}
    prov = {"zotero_item": "ITEM0001", "zotero_attachment": "ATT00001"}
    monkeypatch.setattr(server, "provenance_for_doc", lambda d: prov if d == DOC else None)
    monkeypatch.setattr(server, "import_clips", lambda p, clips, apply, log=print: calls["import"].append(clips))
    monkeypatch.setattr(library, "mark_finished", lambda key, apply, log=print, **kw: calls["finished"].append(key))
    state = {f"K{i:07d}": {"title": f"Paper {i:02d}", "creators": [f"Author {i}"], "date": "2025",
                           "collections": ["Even" if i % 2 == 0 else "Odd"], "epub": f"p{i}.epub",
                           "built": "2026-11-01T00:00:00Z", "added": f"2026-11-{1 + i % 28:02d}T00:00:00Z",
                           "abstract": "about metaphors" if i == 3 else ""}
             for i in range(45)}
    monkeypatch.setattr(server, "_checked_builds", None)  # as after a server start
    config.get().library_dir.mkdir(parents=True)
    (config.get().library_dir / "p3.epub").write_bytes(b"PK fake epub")
    library.save_state(state)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    server.Handler.apply = False
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, calls
    httpd.shutdown()


def req(url, method="GET", body=None, headers=None):
    h = {"x-auth-user": "u", "x-auth-key": hashlib.md5(b"pw").hexdigest(), **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=h)) as r:
            raw = r.read()
            return r.status, raw, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def j(raw):
    return json.loads(raw) if raw else None


def test_kosync_progress_roundtrip(srv):
    base, calls = srv
    assert req(f"{base}/users/auth")[0] == 200
    assert req(f"{base}/syncs/progress/{DOC}")[0] == 204
    st, raw, _ = req(f"{base}/syncs/progress", "PUT", {"document": DOC, "progress": "/body/p[3]", "percentage": 0.4})
    assert st == 200
    st, raw, _ = req(f"{base}/syncs/progress/{DOC}")
    assert st == 200 and j(raw)["percentage"] == 0.4
    assert calls["finished"] == []


def test_bookorbit_prefix_speaks_kosync(srv):
    """CrossNext's BookOrbit sync (on sleep/wake) uses KOSync under /api/v1/koreader. It
    needs its username back from the login, and an empty object, not 204, for a book with
    no progress yet (CrossNext 2.1.0, lib/KOReaderSync/KOReaderSyncClient.cpp)."""
    base, calls = srv
    orbit = f"{base}/api/v1/koreader"
    st, raw, _ = req(f"{orbit}/users/auth")
    assert st == 200 and j(raw) == {"authorized": "OK", "username": "u"}
    st, raw, _ = req(f"{orbit}/syncs/progress/{DOC}?position_kinds=locator,percentage")
    assert st == 200 and j(raw) == {}
    assert req(f"{orbit}/syncs/progress", "PUT", {"document": DOC, "progress": "/body/p[5]", "percentage": 0.25,
                                                  "device": "x4", "device_id": "x4-ab"})[0] == 200
    st, raw, _ = req(f"{orbit}/syncs/progress/{DOC}")
    got = j(raw)
    assert st == 200 and got["document"] == DOC and got["progress"] == "/body/p[5]" and got["percentage"] == 0.25
    assert got["device_id"] == "x4-ab"  # with the position, how the device confirms its own upload
    assert req(f"{base}/syncs/progress/{DOC}")[0] == 200  # same store as CrossPoint Sync
    assert req(f"{base}/api/v1/server-identity")[0] == 404  # legacy server: still syncs


def test_finish_detected_at_100_percent(srv):
    base, calls = srv
    req(f"{base}/syncs/progress", "PUT", {"document": DOC, "percentage": 1})
    req(f"{base}/syncs/progress", "PUT", {"document": "unknown-doc", "percentage": 1})
    assert calls["finished"] == ["ITEM0001"]


def test_clipping_sync_protocol(srv):
    base, calls = srv
    url = f"{base}/api/v1/clippings/{DOC}"
    st, raw, _ = req(f"{url}?cursor=0&limit=1&format=reader")
    assert st == 200 and j(raw) == {"sync_version": 2, "cursor": 0, "more": False, "items": []}
    item = {"id": "c1", "spine": 1, "start_page": 0, "end_page": 0, "pages": 1, "start_word": 0, "end_word": 1,
            "words": 2, "chapter": "Intro", "text": "two words", "created_at": 5, "layout_signature": 0,
            "start_offset": 100, "end_offset": 109}
    st, raw, _ = req(url, "PUT", {"items": [item, {**item, "id": "c2", "start_offset": 200, "end_offset": 209}]})
    assert st == 200 and j(raw) == {"accepted": 2}
    (clips,) = calls["import"]
    assert [(c.spine, c.start, c.end, c.text) for c in clips] == [(1, 100, 109, "two words"), (1, 200, 209, "two words")]
    # paging by revision cursor, the way the device downloads (limit=1)
    st, raw, _ = req(f"{url}?cursor=0&limit=1")
    page1 = j(raw)
    assert page1["more"] is True and page1["items"][0]["id"] == "c1" and page1["items"][0]["deleted"] == 0
    st, raw, _ = req(f"{url}?cursor={page1['cursor']}&limit=1")
    assert j(raw)["items"][0]["id"] == "c2" and j(raw)["more"] is False
    # deletion keeps the body (other devices still need to decode it) and bumps the revision
    req(url, "PUT", {"items": [{"id": "c1", "deleted": 1}]})
    st, raw, _ = req(f"{url}?cursor={page1['cursor'] + 1}&limit=5")
    (gone,) = j(raw)["items"]
    assert gone["id"] == "c1" and gone["deleted"] == 1 and gone["text"] == "two words"
    assert len(calls["import"]) == 1  # deletions don't import anything


def test_auth_enforced_when_configured(srv, monkeypatch):
    from xteiro import config

    base, _ = srv
    monkeypatch.setenv("XTEIRO_SYNC_USER", "u")
    monkeypatch.setenv("XTEIRO_SYNC_PASSWORD", "pw")
    config.get.cache_clear()
    assert req(f"{base}/users/auth")[0] == 200
    assert req(f"{base}/users/auth", headers={"x-auth-key": "nope"})[0] == 401
    assert req(f"{base}/opds")[0] == 401
    good = "Basic " + base64.b64encode(b"u:pw").decode()
    assert req(f"{base}/opds", headers={"Authorization": good})[0] == 200


def _feed(base, path):
    st, raw, hdr = req(base + path)
    assert st == 200, path
    dom = xml.dom.minidom.parseString(raw)  # must be well-formed
    entries = dom.getElementsByTagName("entry")
    titles = [e.getElementsByTagName("title")[0].firstChild.data for e in entries]
    links = {ln.getAttribute("rel"): ln.getAttribute("href") for ln in dom.documentElement.childNodes
             if getattr(ln, "tagName", "") == "link"}
    return titles, links, hdr, entries


def test_opds_navigation_and_paging(srv):
    base, _ = srv
    titles, links, hdr, entries = _feed(base, "/opds")
    assert titles == ["New", "By collection", "All", "Refresh from Zotero"]
    assert "kind=navigation" in hdr["Content-Type"]
    assert links["search"].endswith("/opds/search.xml")
    # All: 45 papers, 20 per page, A-Z
    t1, l1, _, _ = _feed(base, "/opds/all")
    assert len(t1) == 20 and t1 == sorted(t1) and "next" in l1 and "previous" not in l1
    t3, l3, _, _ = _feed(base, "/opds/all?page=3")
    assert len(t3) == 5 and "next" not in l3 and "previous" in l3
    # collections
    tc, _, _, _ = _feed(base, "/opds/collections")
    assert tc == ["Even (23)", "Odd (22)"]
    te, _, _, _ = _feed(base, "/opds/collection/Odd")
    assert len(te) == 20 and all(int(t.split()[-1]) % 2 for t in te)


def test_opds_refresh_pulls_in_background(srv, monkeypatch):
    from xteiro import library, server

    base, _ = srv
    release, entered, pulls = threading.Event(), threading.Event(), []

    def fake_pull(log=print, **kw):
        pulls.append(1)
        entered.set()
        assert release.wait(5)
        return {"built": ["NEW00001"], "unchanged": [], "skipped": [], "failed": [], "removed": []}

    monkeypatch.setattr(library, "pull", fake_pull)
    titles, _, hdr, entries = _feed(base, "/opds/refresh")
    assert titles[0] == "Pull started" and "kind=navigation" in hdr["Content-Type"]
    assert entered.wait(5)
    titles, _, _, _ = _feed(base, "/opds/refresh")  # second tap while the first pull runs
    assert titles[0] == "Pull already running"
    st, raw, _ = req(f"{base}/status")
    assert json.loads(raw)["pulling"] is True
    release.set()
    for _ in range(100):
        if not server.STATUS["pulling"]:
            break
        threading.Event().wait(0.05)
    assert pulls == [1] and server.STATUS["last_pull_error"] is None
    assert "1 built" in server.Handler.pull_status()


def test_opds_search_and_download(srv):
    base, _ = srv
    t, _, _, entries = _feed(base, "/opds/search?q=metaphors")
    assert t == ["Paper 03"]  # abstract match
    t, _, _, _ = _feed(base, "/opds/search?q=author%2007")
    assert t == ["Paper 07"]
    acq = [ln for ln in entries[0].getElementsByTagName("link") if ln.getAttribute("rel") == "http://opds-spec.org/acquisition"]
    assert acq and acq[0].getAttribute("type") == "application/epub+zip"
    href = acq[0].getAttribute("href")
    st, raw, hdr = req(href)
    assert st == 200 and raw == b"PK fake epub" and hdr["Content-Type"] == "application/epub+zip"
    assert req(f"{base}/opds/books/K0000004.epub")[0] == 404  # in state, file missing
    st, raw, _ = req(f"{base}/opds/search.xml")
    assert b"{searchTerms}" in raw


def test_zotero_annotations_mirrored_to_device(srv, monkeypatch):
    from xteiro import config, push, server

    base, calls = srv
    monkeypatch.setenv("XTEIRO_PUSH_HIGHLIGHTS", "1")
    config.get.cache_clear()
    anns = [{"key": "AAAA1111"}, {"key": "BBBB2222"}]

    class FakeZotero:
        def __init__(self, cfg):
            pass

        def annotations(self, att):
            return list(anns)

    def fake_clips(prov, annotations):
        made = [push.Push(a["key"], 1, 10 * i, 10 * i + 5, f"text {a['key']}", "Ch", 1)
                for i, a in enumerate(annotations, 1)]
        return made, []

    monkeypatch.setattr(server, "Zotero", FakeZotero)
    monkeypatch.setattr(server.push, "zotero_clips", fake_clips)
    url = f"{base}/api/v1/clippings/{DOC}"
    st, raw, _ = req(f"{url}?cursor=0&limit=50")
    items = {i["id"]: i for i in j(raw)["items"]}
    assert set(items) == {"z-AAAA1111", "z-BBBB2222"} and items["z-AAAA1111"]["start_offset"] == 10
    cur = j(raw)["cursor"]
    # device deletes one; it must not come back
    req(url, "PUT", {"items": [{"id": "z-AAAA1111", "deleted": 1}]})
    # Zotero deletes the other
    anns.pop()
    server.Handler._last_pull.clear()
    st, raw, _ = req(f"{url}?cursor=0&limit=50")
    final = {i["id"]: i["deleted"] for i in j(raw)["items"]}
    assert final == {"z-AAAA1111": 1, "z-BBBB2222": 1}
    assert calls["import"] == []  # nothing from Zotero is echoed back into Zotero


def test_dry_run_receipt_superseded_by_delete(srv, monkeypatch):
    from xteiro import config, server

    base, _ = srv
    url = f"{base}/api/v1/clippings/{DOC}"
    item = {"id": "saved", "spine": 1, "start_offset": 0, "end_offset": 4, "text": "text"}
    assert req(url, "PUT", {"items": [item]})[0] == 200
    row, = server.receipts(DOC)
    assert row["state"] == "held" and row["attempts"] == 0
    server.process_receipts()
    assert server.receipts(DOC) == [row]
    assert server.receipts(DOC, apply_held=True)[0]["state"] == "pending"

    # The user removed this clip before the worker ran. The current deletion
    # policy keeps Zotero untouched and cancels the older pending creation.
    monkeypatch.setenv("XTEIRO_DEVICE_DELETES", "keep")
    config.get.cache_clear()
    assert req(url, "PUT", {"items": [{"id": "saved", "deleted": 1}]})[0] == 200
    assert server.receipts(DOC) == []


def test_new_progress_preserves_finish_and_retries_after_prune(srv, monkeypatch):
    from contextlib import closing
    from unittest.mock import Mock
    from xteiro import config, library, server

    base, _ = srv
    remote = Mock()
    remote.set_extra_field.side_effect = [RuntimeError("offline"), None]
    monkeypatch.setattr(library, "Zotero", lambda cfg: remote)
    monkeypatch.setenv("XTEIRO_PROGRESS_FIELD", "Progress")
    config.get.cache_clear()
    monkeypatch.setattr(server.Handler, "apply", True)
    library.save_state({"ITEM0001": {"title": "Paper"}})
    url = f"{base}/syncs/progress"
    assert req(url, "PUT", {"document": DOC, "percentage": 1})[0] == 200
    initial_finish = next(r for r in server.receipts(DOC) if r["kind"] == "finish")
    for pct in [1, 0.2]:
        assert req(url, "PUT", {"document": DOC, "percentage": pct})[0] == 200
    assert initial_finish == next(r for r in server.receipts(DOC) if r["kind"] == "finish")
    server.process_receipts()
    rows = {r["kind"]: r for r in server.receipts(DOC)}
    assert rows["finish"]["state"] == "applied"
    assert rows["progress"]["state"] == "pending"
    assert rows["progress"]["percentage"] == 0.2
    assert library.load_state()["ITEM0001"]["progress"] == 0.2
    library.save_state({})  # a pull pruned the finished item during the outage
    with closing(server.db()) as con, con:
        con.execute("update receipts set retry_at=0")
    server.process_receipts()
    assert all(r["state"] == "applied" for r in server.receipts(DOC))
    assert remote.set_extra_field.call_count == 2
    assert remote.set_extra_field.call_args.args[2].startswith("20%")
    assert library.load_state() == {}


def test_dry_run_finish_creates_no_replayable_reading_work(srv):
    from xteiro import library, server

    base, _ = srv
    library.save_state({"ITEM0001": {"title": "Paper"}})
    assert req(f"{base}/syncs/progress", "PUT", {"document": DOC, "percentage": 1})[0] == 200
    assert server.receipts(DOC, apply_held=True) == []


EBOOK = "e" * 32  # a regular ebook on the same device: no build record


@pytest.fixture
def sync(srv, monkeypatch):
    """An apply-mode server with real build-record lookups; imports and deletes are recorded."""
    from contextlib import closing
    from types import SimpleNamespace
    from xteiro import clippings, config, server

    monkeypatch.setenv("XTEIRO_DEVICE_DELETES", "delete")
    config.get.cache_clear()
    monkeypatch.setattr(server.Handler, "apply", True)
    monkeypatch.setattr(server, "provenance_for_doc", clippings.provenance_for_doc)
    s = SimpleNamespace(calls=[], fail=None, url=f"{srv[0]}/api/v1/clippings", process=server.process_receipts)

    def importer(prov, clips, apply, log=print, strict=False):
        if s.fail:
            raise RuntimeError(s.fail)
        s.calls.extend(("import", c.id) for c in clips)

    monkeypatch.setattr(server, "import_clips", importer)
    monkeypatch.setattr(server, "forget_device_clip", lambda prov, cid, *a, **kw: s.calls.append(("forget", cid)))

    def put(*ids, document=EBOOK, **extra):
        items = [{"id": i, "spine": 1, "start_offset": 0, "end_offset": 4, "text": "text", **extra} for i in ids]
        assert req(f"{s.url}/{document}", "PUT", {"items": items})[0] == 200

    def record(text='{"zotero_item": "ITEM0001", "zotero_attachment": "ATT00001"}', document=EBOOK):
        path = config.get().cache / "ATT00001" / "builds" / f"{document}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def sql(statement, *args):
        with closing(server.db()) as con, con:
            con.execute(statement, args)

    s.put, s.record, s.sql, s.counts = put, record, sql, server._receipt_counts
    s.rows = lambda document=EBOOK: {r["id"]: r for r in server.receipts(document)}
    s.states = lambda document=EBOOK: {cid: r["state"] for cid, r in s.rows(document).items()}
    return s


def test_highlights_from_other_ebooks_settle_until_a_build_appears(sync):
    sync.put("a", "b")
    sync.process()
    before = sync.rows()
    assert {r["state"] for r in before.values()} == {"unmatched"}
    assert before["a"]["error"] == "no matching EPUB build"
    assert sync.counts() == {"pending": 0, "retrying": 0, "held": 0, "applied": 0, "unmatched": 2}
    sync.process()
    assert sync.rows() == before  # not tried again
    st, raw, _ = req(f"{sync.url}/{EBOOK}")
    assert {i["id"] for i in j(raw)["items"]} == {"a", "b"}  # still saved, and still served to devices

    sync.put("b", deleted=1)
    sync.process()
    assert sync.states() == {"a": "unmatched", "b": "unmatched"}

    sync.record(document="f" * 32)  # some other book is built
    sync.process()
    assert sync.states() == {"a": "unmatched", "b": "unmatched"} and sync.calls == []
    sync.record()
    sync.process()
    assert sync.states() == {"a": "applied", "b": "applied"}
    assert sync.calls == [("import", "a"), ("forget", "b")]


def test_receipts_left_retrying_by_older_versions_settle_at_startup(sync):
    sync.put("old", "outage")
    sync.sql("update receipts set attempts=8, retry_at=4000000000, error='no matching EPUB build'")
    sync.sql("update receipts set error='Zotero down' where revision=?", sync.rows()["outage"]["revision"])
    sync.process()
    assert sync.states() == {"old": "unmatched", "outage": "pending"}  # other failures keep their backoff
    assert sync.rows()["outage"]["attempts"] == 8


def test_lost_build_record_of_a_known_book_still_alerts(sync):
    path = sync.record()
    sync.put("a")
    sync.process()
    assert sync.states() == {"a": "applied"}
    path.unlink()
    sync.put("b")
    sync.process()
    assert sync.states()["b"] == "pending" and sync.counts()["retrying"] == 1
    sync.record()  # restored: applied on the next pass, without waiting out the backoff
    sync.process()
    assert sync.states() == {"a": "applied", "b": "applied"}


def test_zotero_failure_and_unreadable_record_still_retry(sync):
    sync.put("a")
    sync.process()
    assert sync.states() == {"a": "unmatched"}
    sync.record("{")  # caught half-written
    sync.process()
    assert sync.states() == {"a": "pending"} and sync.counts()["retrying"] == 1
    sync.record()
    sync.fail = "Zotero down"
    sync.sql("update receipts set retry_at=0")
    sync.process()
    assert sync.states() == {"a": "pending"} and sync.rows()["a"]["error"] == "Zotero down"
    sync.fail = None
    sync.sql("update receipts set retry_at=0")
    sync.process()
    assert sync.states() == {"a": "applied"}


def test_build_landing_while_its_highlight_is_checked(sync, monkeypatch):
    from xteiro import clippings, server

    def lookup(document):
        monkeypatch.setattr(server, "provenance_for_doc", clippings.provenance_for_doc)
        sync.record()  # written just after this lookup missed it
        return None

    sync.put("a")
    monkeypatch.setattr(server, "provenance_for_doc", lookup)
    sync.process()
    assert sync.states() == {"a": "unmatched"}
    sync.process()
    assert sync.states() == {"a": "applied"} and sync.calls == [("import", "a")]
