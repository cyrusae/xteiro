"""OpenTelemetry for xteiro, kept in one module.

xteiro depends only on `opentelemetry-api`. With no SDK installed (laptop runs,
tests) every call here is a no-op. The container installs the `otel` extra and
starts under `opentelemetry-instrument`, which sets up the SDK and OTLP exporters
from the OTEL_* environment variables and adds zero-code spans for httpx (Zotero
Web API, Mistral) and context propagation for threading (the `otel` extra installs
only those two instrumentations; sqlite3 spans would be noise).

The server is stdlib `http.server`, which OpenTelemetry can't instrument on its
own, so request spans come from `request()` here.

Telemetry must never break a sync: callbacks swallow their own errors, and
nothing here changes what the server stores or replies.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import contextmanager
from typing import Callable, Iterator

from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.propagate import extract
from opentelemetry.trace import Link, SpanKind, Status, StatusCode  # noqa: F401 (re-exported)

tracer = trace.get_tracer("xteiro")
meter = metrics.get_meter("xteiro")

# Paths probed every few seconds by Kubernetes: no span, no request metric.
UNTRACED = {"/healthcheck", "/healthstatus"}
ORBIT_PREFIX = "/api/v1/koreader"

# Labels stay low-cardinality: route templates, never document hashes or item keys.
REQUEST_SECONDS = meter.create_histogram(
    "http.server.request.duration", unit="s", description="Device-facing HTTP requests")
PULL_SECONDS = meter.create_histogram(
    "xteiro.pull.duration", unit="s", description="One pull of the Zotero tag/collection")
BUILD_SECONDS = meter.create_histogram(
    "xteiro.build.duration", unit="s", description="Building one EPUB from its PDF")
PULL_ITEMS = meter.create_counter(
    "xteiro.pull.items", unit="{item}", description="Items seen by pulls, by result")
RECEIPTS = meter.create_counter(
    "xteiro.receipts.processed", unit="{receipt}", description="Sync receipts the worker tried to apply")
CLIPPINGS = meter.create_counter(
    "xteiro.clippings.received", unit="{clipping}", description="Highlights uploaded by the device")
ANNOTATIONS = meter.create_counter(
    "xteiro.annotations.written", unit="{annotation}",
    description="Zotero annotations created or linked from device highlights")


# ------------------------------------------------------------------ logs

def log_line(msg: str, level: str = "info") -> str:
    """One log line. XTEIRO_LOG_FORMAT=json gives JSON with level, trace_id and
    span_id (what Loki's pipeline extracts); anything else keeps the old text format."""
    if os.environ.get("XTEIRO_LOG_FORMAT", "text").lower() != "json":
        return f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    now = time.time()
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now % 1 * 1000):03d}Z",
           "level": level, "msg": msg}
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        rec["trace_id"] = format(ctx.trace_id, "032x")
        rec["span_id"] = format(ctx.span_id, "016x")
    return json.dumps(rec, ensure_ascii=False)


def emit(msg: str, level: str = "info") -> None:
    print(log_line(msg, level), file=sys.stdout, flush=True)


# ------------------------------------------------------------------ requests

_OPDS_FIXED = {"/opds", "/opds/refresh", "/opds/search.xml", "/opds/new", "/opds/all",
               "/opds/collections", "/opds/search"}
_ROUTES = [
    (re.compile(r"/opds/books/[^/]+\.epub"), "/opds/books/{key}.epub"),
    (re.compile(r"/opds/collection/.+"), "/opds/collection/{name}"),
    (re.compile(r"/syncs/progress/[^/]+"), "/syncs/progress/{document}"),
    (re.compile(r"/api/v1/clippings/[^/]+"), "/api/v1/clippings/{document}"),
]
_FIXED = {"/healthcheck", "/healthstatus", "/status", "/users/auth", "/users/create", "/syncs/progress"}


def route(path: str) -> tuple[str, bool]:
    """(route template, came through BookOrbit's /api/v1/koreader prefix).
    Unknown paths collapse to "other" so scanners can't blow up metric cardinality."""
    path = path.split("?", 1)[0]
    orbit = path.startswith(ORBIT_PREFIX + "/")
    if orbit:
        path = path[len(ORBIT_PREFIX):]
    stripped = path.rstrip("/") or path
    if stripped in _FIXED or stripped in _OPDS_FIXED:
        return stripped, orbit
    for rx, template in _ROUTES:
        if rx.fullmatch(stripped):
            return template, orbit
    return "other", orbit


class _Request:
    status: int | None = None


@contextmanager
def request(method: str, path: str, headers) -> Iterator[_Request]:
    """Server span + duration metric around one request. The handler sets
    `.status` (from send_response). Continues a trace started by Traefik."""
    tmpl, orbit = route(path)
    info = _Request()
    if tmpl in UNTRACED:
        yield info
        return
    carrier = {k.lower(): v for k, v in headers.items()} if headers is not None else {}
    attrs = {"http.request.method": method, "http.route": tmpl, "url.path": path.split("?", 1)[0],
             "xteiro.bookorbit": orbit}
    if ua := carrier.get("user-agent"):
        attrs["user_agent.original"] = ua
    start = time.perf_counter()
    with tracer.start_as_current_span(f"{method} {tmpl}", context=extract(carrier), kind=SpanKind.SERVER,
                                      attributes=attrs, record_exception=True,
                                      set_status_on_exception=True) as span:
        try:
            yield info
        finally:
            labels = {"http.request.method": method, "http.route": tmpl}
            if info.status is not None:
                span.set_attribute("http.response.status_code", info.status)
                labels["http.response.status_code"] = info.status
                if info.status >= 500:
                    span.set_status(Status(StatusCode.ERROR))
            else:
                labels["error.type"] = "no_response"
            REQUEST_SECONDS.record(time.perf_counter() - start, labels)


# ------------------------------------------------------------------ work spans

@contextmanager
def span(name: str, attributes: dict | None = None, *, root: bool = False,
         seconds=None, outcome_label: dict | None = None) -> Iterator[trace.Span]:
    """An internal span. root=True starts a new trace linked to the current one
    (a pull started from a request outlives the request). `seconds` is an optional
    histogram that gets the duration with an `outcome` label (ok/error)."""
    parent_ctx = trace.get_current_span().get_span_context()
    links = [Link(parent_ctx)] if root and parent_ctx.is_valid else None
    kwargs = {"context": otel_context.Context()} if root else {}
    start = time.perf_counter()
    outcome = "ok"
    with tracer.start_as_current_span(name, attributes=attributes, links=links, **kwargs) as s:
        try:
            yield s
        except BaseException:
            outcome = "error"
            raise
        finally:
            if seconds is not None:
                seconds.record(time.perf_counter() - start, {**(outcome_label or {}), "outcome": outcome})


def carry(fn: Callable) -> Callable:
    """Wrap fn to run in the caller's trace context when started on another thread
    (works without the threading instrumentation)."""
    ctx = otel_context.get_current()

    def run(*args, **kwargs):
        token = otel_context.attach(ctx)
        try:
            return fn(*args, **kwargs)
        finally:
            otel_context.detach(token)
    return run


def set_attributes(**attrs) -> None:
    """Attributes on the current span; keys use dots via double underscores (a__b -> a.b)."""
    s = trace.get_current_span()
    for k, v in attrs.items():
        if v is not None:
            s.set_attribute(k.replace("__", "."), v)


def event(name: str, **attrs) -> None:
    trace.get_current_span().add_event(name, {k.replace("__", "."): v for k, v in attrs.items() if v is not None})


# ------------------------------------------------------------------ gauges

def gauge(name: str, read: Callable[[], float | int | dict | None], unit: str = "1", description: str = "") -> None:
    """An observable gauge read at each export. `read` returns a number, a dict of
    {label value: number} for the `state` label, or None to report nothing."""
    def callback(options: CallbackOptions):
        try:
            value = read()
        except Exception:  # never let a broken read stop the export
            return []
        if value is None:
            return []
        if isinstance(value, dict):
            return [Observation(v, {"state": k}) for k, v in value.items()]
        return [Observation(value)]

    meter.create_observable_gauge(name, callbacks=[callback], unit=unit, description=description)
