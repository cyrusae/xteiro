"""Offline regressions for the cases in docs/SYNC-AUDIT.md."""
import json
from unittest.mock import Mock

import httpx
import pymupdf
import pytest

from xteiro import clippings, config, library, zotero


@pytest.fixture
def paper(data_dir, monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "test-only")
    monkeypatch.setenv("ZOTERO_USER_ID", "1")
    config.get.cache_clear()
    pdf_path = data_dir / "source.pdf"
    words = []
    rects = []
    with pymupdf.open() as pdf:
        for pg, lines in enumerate([["echo", "echo"], ["omega"]]):
            page = pdf.new_page()
            for i, line in enumerate(lines):
                page.insert_text((40, 40 + 40 * i), line)
            for word in page.get_text("words"):
                box = list(word[:4])
                start = 5 * len(words)
                words.append({"s": start, "e": start + len(word[4]), "r": [[pg, *box]]})
                rects.append(list(pymupdf.Rect(box) * ~page.transformation_matrix))
        pdf.save(pdf_path)
    prov = {"pdf": str(pdf_path), "zotero_item": "ITEM", "zotero_attachment": "ATT",
            "clipping_header": "Paper", "chapters": [{"spine_index": 1, "blocks": [
                {"text": "echo echo omega", "off": 0, "end": 15, "words": words}]}]}
    prov["source_md5"] = zotero.file_md5(pdf_path)
    remote = Mock()
    remote.get.return_value = {"data": {"md5": prov["source_md5"]}}
    remote.fetch_pdf.return_value = pdf_path
    remote.annotations.return_value = []
    remote.create_highlight.return_value = "NEW"
    monkeypatch.setattr(clippings, "Zotero", lambda cfg: remote)
    return prov, remote, rects


def clip(start=5, end=9, text="echo"):
    return clippings.Clip(1, start, end, 7, "reader-1", "Intro", text)


def annotation(rect, key):
    return {"key": key, "type": "highlight", "text": "echo", "rects": [rect], "page_index": 0}


@pytest.mark.parametrize("same,expected", [(True, "SECOND"), (False, "NEW")])
def test_repeated_quote_uses_pdf_occurrence(paper, same, expected):
    prov, remote, rects = paper
    remote.annotations.return_value = [annotation(rects[0], "FIRST")]
    if same:
        remote.annotations.return_value.append(annotation(rects[1], "SECOND"))
    assert clippings.import_clips(prov, [clip()], True) == [expected]
    if same:
        remote.create_highlight.assert_not_called()
        clippings.forget_device_clip(prov, "reader-1", True)
        remote.delete_annotation.assert_not_called()
    else:
        assert remote.create_highlight.call_args.args[2][0] == pytest.approx(rects[1])


def test_multiple_annotations_at_same_location_require_review(paper, capsys):
    prov, remote, rects = paper
    remote.annotations.return_value = [annotation(rects[1], key) for key in ("A", "B")]
    assert clippings.import_clips(prov, [clip()], True) == []
    remote.create_highlight.assert_not_called()
    assert "multiple Zotero highlights" in capsys.readouterr().out


def test_local_search_defers_ambiguous_quote(paper, monkeypatch, capsys):
    prov, remote, _ = paper
    monkeypatch.setenv("ZOTERO_API_KEY", "")
    config.get.cache_clear()
    assert clippings.import_clips(prov, [clip()], True) == []
    remote.create_highlight.assert_not_called()
    assert "cannot uniquely place" in capsys.readouterr().out
    assert clippings.import_clips(prov, [clip(10, 15, "omega")], True) == ["NEW"]


def test_retry_partial_create_and_delete(paper):
    prov, remote, _ = paper
    remote.create_highlight.side_effect = ["FIRST", RuntimeError("offline"), "SECOND"]
    selection = clip(5, 15, "echo omega")
    assert clippings.import_clips(prov, [selection], True) == ["FIRST"]
    assert clippings.import_clips(prov, [selection], True) == ["SECOND"]
    assert clippings.import_clips(prov, [selection], True) == []
    assert [c.args[1] for c in remote.create_highlight.call_args_list] == [0, 1, 1]
    remote.delete_annotation.side_effect = [None, RuntimeError("offline"), None]
    assert clippings.forget_device_clip(prov, selection.id, True) == ["FIRST"]
    assert clippings.forget_device_clip(prov, selection.id, True) == ["SECOND"]
    assert [c.args[0] for c in remote.delete_annotation.call_args_list] == ["FIRST", "SECOND", "SECOND"]
    assert json.loads((config.get().cache / "ATT" / "imported.json").read_text()) == {}


def test_late_finish_and_legacy_prune(data_dir, monkeypatch):
    remote = Mock()
    remote.tagged_items.return_value = []
    remote.collections.return_value = []
    monkeypatch.setattr(library, "Zotero", lambda cfg: remote)
    library.mark_finished("PRUNED", True)
    remote.retag.assert_not_called()
    assert library.load_state() == {}
    library.save_state({"PRUNED": {"finished": "yesterday"}})
    assert library.pull()["removed"] == ["PRUNED"]
    assert library.load_state() == {}


def test_download_redirect_scopes_credentials(data_dir, monkeypatch):
    monkeypatch.setenv("ZOTERO_API_KEY", "dummy")
    monkeypatch.setenv("ZOTERO_USER_ID", "1")
    config.get.cache_clear()
    requests = []

    def respond(req):
        requests.append(req)
        if req.url.host == "api.zotero.org":
            return httpx.Response(302, headers={"Location": "https://storage.example/file"})
        return httpx.Response(200, content=b"%PDF-1.7")

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    z = zotero.Zotero()
    assert z.fetch_pdf({"key": "ATT"}).read_bytes() == b"%PDF-1.7"
    origin, storage = requests
    assert origin.headers["Authorization"] == "Bearer dummy"
    assert "Authorization" not in storage.headers and "Zotero-API-Key" not in storage.headers


def test_quote_preserves_math_operators_and_normalizes_accents():
    assert clippings._quote("x + y") != clippings._quote("x − y")
    assert clippings._quote("e\u0301\n  x") == clippings._quote("é x")


def test_native_text_keeps_repeated_words_and_ignores_duplicate_boxes(paper):
    prov, _, _ = paper
    with pymupdf.open(prov["pdf"]) as pdf:
        first, second = [w[:4] for w in pdf[0].get_text("words")]
        assert clippings.pdf_text(pdf, 0, [first, first, second]) == "echo echo"


def test_shared_selection_is_deleted_after_last_device_id(paper):
    from dataclasses import replace

    prov, remote, _ = paper
    first = clip()
    second = replace(first, id="another-reader")
    assert clippings.import_clips(prov, [first, second], True) == ["NEW"]
    assert clippings.forget_device_clip(prov, first.id, True) == []
    remote.delete_annotation.assert_not_called()
    assert clippings.forget_device_clip(prov, second.id, True) == ["NEW"]


def test_distinct_offsets_sharing_one_annotation_transfer_ownership(paper):
    prov, remote, _ = paper
    first = clip()
    # Including the following whitespace changes the clip key but covers the same word.
    second = clippings.Clip(1, 5, 10, 7, "other", "Intro", "echo ")
    assert clippings.import_clips(prov, [first, second], True) == ["NEW", "NEW"]
    remote.create_highlight.assert_called_once()
    assert clippings.forget_device_clip(prov, first.id, True) == []
    assert clippings.forget_device_clip(prov, second.id, True) == ["NEW"]
    remote.delete_annotation.assert_called_once_with("NEW")


@pytest.mark.parametrize("change", ["source", "destination", "unfingerprinted"])
def test_revision_mismatch_blocks_writes(paper, change):
    prov, remote, _ = paper
    if change == "source":
        with pymupdf.open(prov["pdf"]) as pdf:
            pdf.new_page(pno=0)
            pdf.saveIncr()
    elif change == "destination":
        remote.get.return_value["data"]["md5"] = "changed"
    else:
        del prov["source_md5"]
    with pytest.raises(ValueError, match="PDF|attachment"):
        clippings.import_clips(prov, [clip()], True)
    remote.create_highlight.assert_not_called()


def test_build_from_another_machine_finds_its_pdf(paper):
    """Provenance built on the laptop records a laptop path; on the homelab the
    same PDF is fetched (and fingerprint-checked) instead of failing the import."""
    prov, remote, _ = paper
    prov["pdf"] = "/Users/someone/Zotero/storage/ATT/paper.pdf"
    assert clippings.import_clips(prov, [clip()], True) == ["NEW"]
    remote.fetch_pdf.assert_called_once()
    assert clippings.import_clips(prov, [clip(10, 15, "omega")], False) == []  # dry run reads it too


def test_pull_keeps_reading_updates_from_another_process(data_dir, monkeypatch):
    import subprocess
    import sys

    remote = Mock()
    remote.tagged_items.return_value = [{"key": "BOOK", "data": {}}]
    remote.collections.return_value = []
    remote.pdf_attachment.return_value = {"key": "ATT"}
    remote.load.return_value = zotero.Item("BOOK", "ATT", data_dir / "source.pdf", "New title")
    monkeypatch.setattr(library, "Zotero", lambda cfg: remote)
    library.save_state({"BOOK": {"title": "Old title", "progress": 0.1}})

    def build(att, lib, **kwargs):
        subprocess.run([sys.executable, "-c",
                        "from xteiro.library import record_progress; record_progress('BOOK', 0.62, False)"],
                       check=True, timeout=10)
        path = lib / "book.epub"
        path.touch()
        return path

    monkeypatch.setattr(library, "build", build)
    assert library.pull()["built"] == ["BOOK"]
    assert library.load_state()["BOOK"]["title"] == "New title"
    assert library.load_state()["BOOK"]["progress"] == 0.62


def _serve_test_library(port_pipe, prov, calls_path, fail_second):
    """Spawn an independent xteiro process with a disk-recorded fake Zotero."""
    from http.server import ThreadingHTTPServer
    from xteiro import server

    remote = Mock()
    remote.get.return_value = {"data": {"md5": prov["source_md5"]}}
    remote.annotations.return_value = []

    def create(att, pg, *args):
        if fail_second and pg == 1:
            raise RuntimeError("simulated outage")
        with calls_path.open("a") as stream:
            print(pg, file=stream)
        return f"PAGE{pg}"

    remote.create_highlight.side_effect = create
    def finish(item, add, remove, remove_from):
        if fail_second:
            raise RuntimeError("simulated outage")
        with calls_path.open("a") as stream:
            print(f"finish {item} {add} {remove}", file=stream)

    def progress(item, field, value):
        with calls_path.open("a") as stream:
            print(f"progress {item} {value}", file=stream)

    remote.retag.side_effect = finish
    remote.set_extra_field.side_effect = progress
    clippings.Zotero = library.Zotero = lambda cfg: remote

    class TestServer(ThreadingHTTPServer):
        def server_activate(self):
            super().server_activate()
            port_pipe.send(self.server_port)

    server.ThreadingHTTPServer = TestServer
    server.serve("127.0.0.1", 0, True, pull_every=None)


@pytest.mark.parametrize("operation", ["clipping", "finish"])
def test_receipt_recovers_after_server_restart(data_dir, paper, operation, monkeypatch):
    import multiprocessing
    import time
    from contextlib import closing
    from xteiro import server

    prov, _, _ = paper
    doc = "a" * 32
    builds = config.get().cache / "ATT" / "builds"
    builds.mkdir(parents=True)
    (builds / f"{doc}.json").write_text(json.dumps(prov))
    ctx = multiprocessing.get_context("spawn")
    calls = data_dir / "zotero-writes"
    if operation == "finish":
        library.save_state({"ITEM": {"title": "Paper"}})
        for key, value in {"XTEIRO_ON_FINISH": "remove", "XTEIRO_TAG": "send",
                           "XTEIRO_FINISHED_TAG": "read", "XTEIRO_PROGRESS_FIELD": "Progress"}.items():
            monkeypatch.setenv(key, value)
    for first in (True, False):
        reader, writer = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_serve_test_library, args=(writer, prov, calls, first))
        proc.start()
        writer.close()
        try:
            assert reader.poll(10), "server failed to bind"
            port = reader.recv()
            if first:
                headers = {"x-auth-user": "tester"}
                base = f"http://127.0.0.1:{port}"
                if operation == "finish":
                    response = httpx.put(f"{base}/syncs/progress", headers=headers,
                                         json={"document": doc, "percentage": 1})
                    assert response.status_code == 200 and response.json()["document"] == doc
                else:
                    response = httpx.put(f"{base}/api/v1/clippings/{doc}", headers=headers,
                                         json={"items": [{"id": "clip", "spine": 1, "start_offset": 5,
                                                          "end_offset": 15, "text": "echo omega"}]})
                    assert response.json() == {"accepted": 1}
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                rows = {r["kind"]: r for r in server.receipts(doc)}
                row = rows.get(operation, {})
                reached = bool(row.get("error")) if first else row.get("state") == "applied"
                if reached:
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f"worker failed to process receipt: {rows}")
        finally:
            proc.terminate()
            proc.join(5)
            reader.close()
        if first:
            if operation == "finish":
                assert rows["progress"]["state"] == "applied"
                assert library.load_state()["ITEM"]["progress"] == 1
            else:
                assert calls.read_text().splitlines() == ["0"]
            assert "simulated outage" in row["error"]
            # Advance the retry deadline so the restart test takes seconds.
            with closing(server.db()) as con, con:
                con.execute("update receipts set retry_at=0")
    writes = calls.read_text().splitlines()
    if operation == "finish":
        assert len(writes) == 2
        assert writes[0].startswith("progress ITEM 100%")
        assert writes[1] == "finish ITEM ['read'] ['send']"
        assert library.load_state()["ITEM"]["finished"]
    else:
        assert writes == ["0", "1"]


def test_legacy_receipts_held_until_selected(data_dir, monkeypatch):
    from contextlib import closing
    from xteiro import server

    doc = "b" * 32
    with closing(server.db()) as con, con:
        con.execute("delete from meta where k='receipt_migration'")
        for i, (cid, deleted) in enumerate([("clip", 0), ("removed", 1), ("z-REMOTE", 0)], 1):
            con.execute("insert into clippings values (?,?,?,?,?,?)",
                        ("u", doc, cid, i, deleted, json.dumps({"id": cid, "start_offset": 1})))
    assert [(r["id"], r["state"]) for r in server.receipts()] == [("clip", "held")]
    server.process_receipts()
    assert server.receipts()[0]["attempts"] == 0
    assert server.receipts("wrong", apply_held=True) == []
    assert server.receipts(doc, apply_held=True)[0]["state"] == "pending"


def test_sd_match_uses_actual_epub_and_refuses_ambiguous_metadata(data_dir):
    from xteiro.build import koreader_partial_md5

    sd = data_dir / "sd"
    sd.mkdir()
    epub = sd / "renamed.epub"
    epub.write_bytes(b"old book" * 3000)
    old = koreader_partial_md5(epub)
    latest = "f" * 32
    builds = config.get().cache / "ATT" / "builds"
    builds.mkdir(parents=True)
    current = {"koreader_hash": latest, "epub": "book.epub", "clipping_header": "Paper (Author)",
               "zotero_attachment": "ATT"}
    (builds.parent / "provenance.json").write_text(json.dumps(current))
    for digest in (old, latest):
        (builds / f"{digest}.json").write_text(json.dumps({**current, "koreader_hash": digest}))
    store = clippings.Store(4, "Paper", "Author", "/renamed.epub", [])
    assert clippings.find_provenance(store, sd)["koreader_hash"] == old
    epub.unlink()
    assert clippings.find_provenance(store, sd) is None
    (builds / f"{old}.json").unlink()
    assert clippings.find_provenance(store, sd) == current
    store.title = "Pap"
    assert clippings.find_provenance(store, sd) is None
