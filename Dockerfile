# xteiro server: OPDS library + CrossPoint highlight sync, pulling from the Zotero Web API.
FROM python:3.12-slim

# DejaVu for generated cover title cards
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    XTEIRO_DATA_DIR=/data PATH="/app/.venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra otel --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra otel

# Telemetry: started under opentelemetry-instrument (SDK + httpx/threading spans).
# Traces and metrics go to OTEL_EXPORTER_OTLP_ENDPOINT (set by the cluster's otel
# component). Logs stay on stdout as JSON for the log collector, not OTLP.
# compose.yaml turns the exporters off for runs with no collector.
ENV OTEL_SERVICE_NAME=xteiro OTEL_LOGS_EXPORTER=none XTEIRO_LOG_FORMAT=json

RUN useradd --create-home --uid 1000 xteiro && mkdir -p /data && chown xteiro /data
USER xteiro
VOLUME /data
EXPOSE 8722
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8722/healthcheck')"

ENTRYPOINT ["opentelemetry-instrument", "xteiro"]
CMD ["serve", "--apply", "--pull-every", "15"]
