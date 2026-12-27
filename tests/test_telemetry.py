"""Telemetry: request spans for the stdlib server, pull/receipt spans, metrics, JSON logs.
Uses the OTel SDK's in-memory exporters (dev dependency); nothing leaves the process."""

from __future__ import annotations

import json
import threading

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from test_server import DOC, req, srv  # noqa: F401 (fixture)

SPANS = InMemorySpanExporter()
READER = InMemoryMetricReader()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_provider)
metrics.set_meter_provider(MeterProvider(metric_readers=[READER]))


@pytest.fixture(autouse=True)
def clear_spans():
    SPANS.clear()
    yield


def _points(name):
    data = READER.get_metrics_data()
    out = []
    for rm in data.resource_metrics if data else []:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    out.extend(m.data.data_points)
    return out


@pytest.mark.parametrize("path,expected", [
    ("/syncs/progress/abc123", ("/syncs/progress/{document}", False)),
    ("/api/v1/koreader/syncs/progress/abc", ("/syncs/progress/{document}", True)),
    ("/api/v1/clippings/abc?cursor=0&limit=50", ("/api/v1/clippings/{document}", False)),
    ("/opds/books/ABCD1234.epub", ("/opds/books/{key}.epub", False)),
    ("/opds/collection/Some%20Name", ("/opds/collection/{name}", False)),
    ("/opds/", ("/opds", False)),
    ("/wp-login.php", ("other", False)),
])
def test_route_templates(path, expected):
    from xteiro import telemetry

    assert telemetry.route(path) == expected


def test_request_span_continues_traefik_trace(srv):  # noqa: F811
    base, _ = srv
    parent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    st, _, _ = req(f"{base}/syncs/progress/{DOC}", headers={"traceparent": parent})
    assert st in (200, 204)
    (span,) = [s for s in SPANS.get_finished_spans() if s.kind == trace.SpanKind.SERVER]
    assert span.name == "GET /syncs/progress/{document}"
    assert span.attributes["http.route"] == "/syncs/progress/{document}"
    assert span.attributes["http.response.status_code"] == st
    assert format(span.context.trace_id, "032x") == "0af7651916cd43dd8448eb211c80319c"
    assert any(p.attributes.get("http.route") == "/syncs/progress/{document}"
               for p in _points("http.server.request.duration"))


def test_healthcheck_is_not_traced(srv):  # noqa: F811
    base, _ = srv
    assert req(f"{base}/healthcheck")[0] == 200
    assert not [s for s in SPANS.get_finished_spans() if s.kind == trace.SpanKind.SERVER]


def test_auth_failure_status_recorded(srv, monkeypatch):  # noqa: F811
    monkeypatch.setenv("XTEIRO_SYNC_USER", "u")
    monkeypatch.setenv("XTEIRO_SYNC_PASSWORD", "other")
    from xteiro import config

    config.get.cache_clear()
    base, _ = srv
    assert req(f"{base}/users/auth")[0] == 401
    (span,) = [s for s in SPANS.get_finished_spans() if s.kind == trace.SpanKind.SERVER]
    assert span.attributes["http.response.status_code"] == 401


def test_pull_is_its_own_trace_linked_to_the_request(data_dir, monkeypatch):
    from xteiro import library, server, telemetry

    monkeypatch.setattr(library, "pull", lambda log=print, **kw: {"built": ["A"], "unchanged": ["B", "C"],
                                                                  "skipped": [], "failed": [], "removed": []})
    with telemetry.tracer.start_as_current_span("GET /opds/refresh") as req_span:
        assert server.start_pull()
    for _ in range(100):
        if not server.PULLING.locked() and any(x.name == "xteiro.pull" for x in SPANS.get_finished_spans()):
            break
        threading.Event().wait(0.05)
    (pull,) = [s for s in SPANS.get_finished_spans() if s.name == "xteiro.pull"]
    assert pull.parent is None
    assert [link.context.span_id for link in pull.links] == [req_span.get_span_context().span_id]
    assert pull.attributes["xteiro.pull.built"] == 1 and pull.attributes["xteiro.pull.unchanged"] == 2
    assert any(p.attributes == {"trigger": "refresh", "outcome": "ok"} for p in _points("xteiro.pull.duration"))


def test_failed_pull_marks_span_error(data_dir, monkeypatch):
    from xteiro import library, server

    def boom(log=print, **kw):
        raise RuntimeError("zotero down")

    monkeypatch.setattr(library, "pull", boom)
    server.run_pull()
    (pull,) = [s for s in SPANS.get_finished_spans() if s.name == "xteiro.pull"]
    assert pull.status.status_code == trace.StatusCode.ERROR
    assert server.STATUS["last_pull_error"] == "zotero down"


def test_json_logs_carry_trace_ids(monkeypatch):
    from xteiro import telemetry

    monkeypatch.setenv("XTEIRO_LOG_FORMAT", "json")
    with telemetry.tracer.start_as_current_span("x") as s:
        rec = json.loads(telemetry.log_line("hello", "warning"))
    assert rec["msg"] == "hello" and rec["level"] == "warning"
    assert rec["trace_id"] == format(s.get_span_context().trace_id, "032x")
    assert rec["span_id"] == format(s.get_span_context().span_id, "016x")


def test_text_logs_by_default(monkeypatch):
    from xteiro import telemetry

    monkeypatch.delenv("XTEIRO_LOG_FORMAT", raising=False)
    line = telemetry.log_line("hello")
    assert line.startswith("[") and line.endswith("] hello")


def test_gauges_report_receipts_and_pull(data_dir):
    from xteiro import server

    server.register_gauges()
    server.STATUS["last_pull"] = 1234.0
    assert server._receipt_counts() == {"pending": 0, "retrying": 0, "held": 0, "applied": 0, "unmatched": 0}
    assert [p.value for p in _points("xteiro.pull.last_success")] == [1234.0]


def test_probe_requests_are_not_logged(srv, monkeypatch):  # noqa: F811
    from xteiro import server

    lines = []
    monkeypatch.setattr(server, "log", lambda msg, level="info": lines.append(msg))
    base, _ = srv
    req(f"{base}/healthcheck")
    req(f"{base}/status")
    assert not any("/healthcheck" in l for l in lines), lines
    assert any("/status" in l for l in lines), lines
