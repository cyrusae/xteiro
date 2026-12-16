"""Keep a folder of device-ready EPUBs in step with a Zotero tag.

`pull()` finds every item tagged XTEIRO_TAG (default "to-xteink"), and (re)builds
its EPUB into <data>/out/library/ when it's new, its PDF changed (Zotero's md5),
or the builder changed (BUILDER_VERSION). Items that lose the tag drop out of the
library; their provenance stays in cache/ so late highlights still import.

State: <data>/cache/library.json  {item_key: {attachment, md5, builder_version, epub, title, ...}}
Nothing is written to Zotero by pulling.
"""

from __future__ import annotations

import json
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

from . import config, telemetry
from .build import BUILDER_VERSION, build
from .zotero import Zotero
from .storage import exclusive


def state_path() -> Path:
    return config.get().cache / "library.json"


def load_state() -> dict:
    p = state_path()
    return json.loads(p.read_text()) if p.exists() else {}


def save_state(state: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(p)


@contextmanager
def _edit_catalog():
    with exclusive(config.get().cache / ".catalog.lock"):
        state = load_state()
        yield state
        save_state(state)


def _update_entry(key, changes):
    with _edit_catalog() as state:
        if key in state:
            state[key].update(changes)


def selected_items(z: Zotero, cfg: config.Config, log=print) -> list[dict]:
    """Union of items carrying XTEIRO_TAG and items in XTEIRO_COLLECTION (recursive)."""
    by_key: dict[str, dict] = {}
    src = []
    if cfg.tag:
        tagged = z.tagged_items(cfg.tag)
        by_key.update((i["key"], i) for i in tagged)
        src.append(f"{len(tagged)} tagged {cfg.tag!r}")
    if cfg.collection:
        col = z.find_collection(cfg.collection)
        inside = z.collection_items(col["key"])
        by_key.update((i["key"], i) for i in inside)
        src.append(f"{len(inside)} in collection {col['name']!r}")
    if not src:
        raise SystemExit("nothing selects items: set XTEIRO_TAG and/or XTEIRO_COLLECTION")
    if cfg.skip_finished and cfg.finished_tag:
        done = [k for k, i in by_key.items() if cfg.finished_tag in {t["tag"] for t in i["data"].get("tags", [])}]
        for k in done:
            del by_key[k]
        if done:
            src.append(f"{len(done)} skipped as {cfg.finished_tag!r}")
    log(f"{len(by_key)} item(s): {', '.join(src)} ({'Web API' if cfg.web else 'local Zotero'})")
    return list(by_key.values())


PROGRESS_STEP = 0.05  # write to Zotero when progress moves this much (or a day passes)


def record_progress(item_key: str, pct: float, apply: bool, log=print, *, accepted_at: int | None = None) -> None:
    """Keep the latest reading progress in library.json (shown in the catalog) and,
    throttled, in the item's Extra field as e.g. 'Xteink-Progress: 62% (2026-11-24)'."""
    with exclusive(config.get().cache / ".reading.lock"):
        _record_progress(item_key, pct, apply, log, accepted_at)


def _record_progress(item_key, pct, apply, log, accepted_at):
    cfg = config.get()
    ent = load_state().get(item_key)
    if ent is None and accepted_at is None:
        return
    ent = ent or {}  # a queued write can outlive its catalog entry
    pct = max(0.0, min(1.0, pct))
    today = time.strftime("%Y-%m-%d", time.localtime(accepted_at))
    changes = {"progress": pct, "progress_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(accepted_at))}
    last = ent.get("progress_written")  # [pct, date]
    due = cfg.progress_field and (last is None or abs(pct - last[0]) >= PROGRESS_STEP
                                  or (pct >= 0.999) != (last[0] >= 0.999) or (last[1] != today and pct != last[0]))
    try:
        if due:
            value = f"{round(pct * 100)}% ({today})"
            if apply:
                Zotero(cfg).set_extra_field(item_key, cfg.progress_field, value)
                changes["progress_written"] = [pct, today]
                log(f"progress {item_key}: {cfg.progress_field}: {value}")
            else:
                log(f"progress {item_key}: would set {cfg.progress_field}: {value} (dry run)")
    finally:
        _update_entry(item_key, changes)


def mark_finished(item_key: str, apply: bool, log=print, *, accepted_at: int | None = None) -> None:
    """Device said the book is finished: tidy Zotero per XTEIRO_ON_FINISH."""
    with exclusive(config.get().cache / ".reading.lock"):
        _mark_finished(item_key, apply, log, accepted_at)


def _mark_finished(item_key, apply, log, accepted_at):
    cfg = config.get()
    ent = load_state().get(item_key)
    if ent is None and accepted_at is None:
        return
    ent = ent or {}
    if ent.get("finished"):
        return
    if cfg.on_finish == "none":
        return
    z = Zotero(cfg)
    add = [cfg.finished_tag] if cfg.finished_tag else []
    remove, leave = [], []
    if cfg.on_finish == "remove":
        if cfg.tag:
            remove.append(cfg.tag)
        if cfg.collection:
            col = z.find_collection(cfg.collection)
            # leave the configured collection and any of its subcollections the item is in
            cols = z.collections()
            under = {col["key"]}
            changed = True
            while changed:
                new = {c["key"] for c in cols if c["parent"] in under} - under
                changed = bool(new)
                under |= new
            item_cols = set(z.get(f"items/{item_key}")["data"].get("collections", []))
            leave = sorted(item_cols & under)
    what = ", ".join([f"+tag {t}" for t in add] + [f"-tag {t}" for t in remove] + [f"-collection {c}" for c in leave])
    title = ent.get("title", item_key)[:60]
    if not apply:
        log(f"finished {item_key} {title!r}: would {what or 'do nothing'} (dry run)")
        return
    z.retag(item_key, add=add, remove=remove, remove_from=leave)
    _update_entry(item_key, {"finished": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(accepted_at))})
    log(f"finished {item_key} {title!r}: {what or 'no change'}")


def pull(prune: bool = True, force: bool = False, log=print) -> dict:
    with exclusive(config.get().cache / ".pull.lock"):
        return _pull(prune, force, log)


def _pull(prune, force, log):
    cfg = config.get()
    z = Zotero(cfg)
    lib = cfg.library_dir
    lib.mkdir(parents=True, exist_ok=True)
    state = load_state()
    seen: set[str] = set()
    summary = {"built": [], "unchanged": [], "skipped": [], "failed": [], "removed": []}

    items = selected_items(z, cfg, log)
    telemetry.set_attributes(xteiro__pull__selected=len(items))
    colnames = {c["key"]: c["name"] for c in z.collections()}
    for it in items:
        key = it["key"]
        title = it["data"].get("title", key)
        seen.add(key)
        try:
            att = z.pdf_attachment(key)
            if att is None:
                log(f"  skip {key} {title[:50]!r}: no PDF attachment")
                summary["skipped"].append(key)
                continue
            prev = state.get(key, {})
            md5 = att.get("md5") or ""
            fresh = (prev.get("attachment") == att["key"] and prev.get("md5") == md5
                     and prev.get("builder_version") == BUILDER_VERSION and (lib / prev.get("epub", "")).is_file())
            cols = sorted(colnames[c] for c in it["data"].get("collections", []) if c in colnames)
            read_before = bool(cfg.finished_tag) and cfg.finished_tag in {t["tag"] for t in it["data"].get("tags", [])}
            if fresh and not force:
                if prev.get("collections") != cols or prev.get("read_before") != read_before:
                    _update_entry(key, {"collections": cols, "read_before": read_before})
                summary["unchanged"].append(key)
                continue
            log(f"  build {key} {title[:60]!r}")
            with telemetry.span("xteiro.build", {"zotero.item": key, "zotero.attachment": att["key"],
                                                 "xteiro.builder_version": BUILDER_VERSION},
                                seconds=telemetry.BUILD_SECONDS):
                item = z.load(att["key"])
                epub = build(att["key"], lib, item=item, label=cols[-1] if cols else None)
            if prev.get("epub") and prev["epub"] != epub.name:
                (lib / prev["epub"]).unlink(missing_ok=True)
            fields = {
                "collections": cols, "read_before": read_before,
                "attachment": att["key"], "md5": md5, "builder_version": BUILDER_VERSION, "epub": epub.name,
                "title": item.title, "creators": item.creators, "date": item.date, "abstract": item.abstract,
                "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "added": prev.get("added") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            with _edit_catalog() as latest:
                latest.setdefault(key, {}).update(fields)
            summary["built"].append(key)
        except Exception as e:  # one bad PDF shouldn't stop the rest
            log(f"  FAILED {key} {title[:50]!r}: {e}")
            log("".join(traceback.format_exc(limit=3)))
            summary["failed"].append(key)

    if prune:
        with _edit_catalog() as state:
            for key in [k for k in state if k not in seen]:
                ent = state.pop(key)
                if ent.get("epub"):
                    (lib / ent["epub"]).unlink(missing_ok=True)
                log(f"  removed {key} {ent.get('title', '')[:50]!r} (tag gone)")
                summary["removed"].append(key)

    log("pull: " + ", ".join(f"{k} {len(v)}" for k, v in summary.items()))
    return summary
