# Running xteiro on a homelab

The server half (`xteiro serve`) is meant to run somewhere always-on, so the X4 can sync whenever it's on Wi-Fi. Everything it needs is configured by environment variables, and all its state lives in one directory (`XTEIRO_DATA_DIR`).

## What changes from the laptop setup

| | Laptop | Homelab |
|---|---|---|
| Zotero access | Zotero desktop's local API (`localhost:23119`), must be running | **Zotero Web API** (`ZOTERO_API_KEY` + `ZOTERO_USER_ID`), no desktop needed |
| PDFs | read from `~/Zotero/storage` | downloaded through the Web API into `<data>/pdfs/` (needs Zotero file sync), or a mounted copy of the storage folder via `ZOTERO_STORAGE` |
| Writing highlights | `zotero-cli` (places by text search) | Web API with exact rectangles |
| Running | `uv run xteiro serve` | container or systemd, `--pull-every 15` |

### Zotero API key

At <https://www.zotero.org/settings/keys>: create a key with **Allow library access** and **Allow write access** (write is needed to add highlights). The page also shows your numeric user ID. Put both in `.env`.

PDF downloads through the Web API only work if the attachment files are synced to zotero.org storage. If you use WebDAV or don't sync files, mount the storage directory into the container instead and set `ZOTERO_STORAGE`.

## Docker / compose

```sh
git clone <this repo> xteiro && cd xteiro
cp .env.example .env    # fill in ZOTERO_API_KEY, ZOTERO_USER_ID, XTEIRO_SYNC_USER/PASSWORD
docker compose up -d --build
docker compose logs -f
```

- Data is kept in `./data` (EPUB library, provenance, import ledgers, sync database). Back up this directory; it is what lets highlights from old builds still map back.
- The default command is `serve --apply --pull-every 15`: re-pull the tag/collection every 15 minutes, write highlights to Zotero, and apply `XTEIRO_ON_FINISH` when a book is finished.
- One-off commands: `docker compose run --rm xteiro pull`, `docker compose run --rm xteiro config`.
- Inspect clipping, progress, and finish receipts with `docker compose run --rm xteiro receipts`. Pending operations resume when the apply-mode server starts.
- Health: `GET /healthcheck`; a JSON summary of the last pull and sync is at `GET /status`.

## Without Docker (systemd)

```ini
# /etc/systemd/system/xteiro.service
[Service]
WorkingDirectory=/opt/xteiro
EnvironmentFile=/opt/xteiro/.env
Environment=XTEIRO_DATA_DIR=/var/lib/xteiro
ExecStart=/usr/local/bin/uv run --frozen xteiro serve --apply --pull-every 15
User=xteiro
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Pointing the device at it

- OPDS: `http://<homelab>:8722/opds`, Basic auth with `XTEIRO_SYNC_USER` / `XTEIRO_SYNC_PASSWORD`.
- CrossPoint Sync: `http://<homelab>:8722`, same credentials, server type **Other**, match **Binary**, **Sync Clippings** on.
- BookOrbit (CrossNext 2.1.0+, for progress sync on sleep/wake): server `http://<homelab>:8722` (type the `http://`; a bare host becomes `https://`), same credentials, then **Authenticate** and turn on **Sync on sleep** / **Sync on wake**. Progress only; highlights still go through CrossPoint Sync. Don't use its Catalog row: xteiro has no BookOrbit catalogue API.
- If the device reaches the server under a different name than it calls itself (reverse proxy, port mapping), set `XTEIRO_PUBLIC_URL` so OPDS download links are correct.

## Security

Plain HTTP, intended for a trusted LAN. KOSync sends an MD5 of the password, and OPDS uses Basic auth, so anyone on the network path can replay them. If it's reachable from outside your LAN, put it behind a TLS reverse proxy (Caddy, Traefik) and keep the credentials set. Unset credentials mean **any** username/password is accepted.

## Moving from the laptop

Stop the source server and any active pulls before copying the data directory. Preserve `cache/` (including archived builds, ledgers, the sync database, and pending receipts), `out/library/`, and any downloaded `pdfs/`. Start the destination with the same Zotero library and review its finish and deletion settings before enabling writes. Pending work resumes under the destination settings.

Archived provenance records the absolute path of the PDF each book was built from, which won't exist on the new machine. That's fine: highlight import looks for the same PDF in the destination's Zotero storage copy, then its download cache, then fetches it through the Web API, and accepts it only if its MD5 matches the build's fingerprint (`zotero.source_pdf`). So don't force a rebuild after moving: existing reader copies keep mapping as long as `cache/` came along. A rebuild is only needed if the PDF in Zotero has changed since the book was built.

## Kubernetes and telemetry

The image is ready for a cluster with an OpenTelemetry collector. It starts under `opentelemetry-instrument`, so traces and metrics go to OTLP and logs go to stdout as JSON (`level`, `msg`, `trace_id`, `span_id`). Without a collector, turn the exporters off as `compose.yaml` does.

### Environment the manifest sets

| Variable | Value |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | the collector's OTLP/HTTP address, e.g. `http://alloy.monitoring.svc.cluster.local:4318` |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` |
| `OTEL_RESOURCE_ATTRIBUTES` | `deployment.environment.name=prod` (or `dev`) |
| `OTEL_SERVICE_NAME` | `xteiro` (already the image default) |
| `XTEIRO_PUBLIC_URL` | the address the device uses, so OPDS links are right |
| Zotero and device credentials | from a Secret: `ZOTERO_API_KEY`, `ZOTERO_USER_ID`, `XTEIRO_SYNC_USER`, `XTEIRO_SYNC_PASSWORD` (and `MISTRAL_KEY` if used). Leaving the sync user unset accepts any login. |

### What it emits

- **Request spans** for every device and OPDS request except `/healthcheck`, named by route (`GET /syncs/progress/{document}`), with status code and whether the call came through BookOrbit's `/api/v1/koreader` prefix. A `traceparent` header from a reverse proxy is continued. The stdlib server has no auto-instrumentation, so these come from `telemetry.request()`.
- **Work spans:** `xteiro.pull` (its own trace, linked to the request when started from Refresh; counts per result), `xteiro.build` per book, `xteiro.receipt` per sync receipt the worker applies (kind, attempt, outcome), `xteiro.clippings.import`, and an `xteiro.source_pdf` event saying where a build's PDF was found (recorded path, Zotero storage, download cache, Web API) and whether its fingerprint matched.
- **Zero-code spans** for outgoing Zotero Web API and Mistral calls (httpx).
- **Metrics** (names as Prometheus shows them with its default OTLP translation; `job="xteiro"`):
  - `http_server_request_duration_seconds` by method, route, status
  - `xteiro_pull_duration_seconds` by trigger and outcome; `xteiro_pull_items_total` by result
  - `xteiro_build_duration_seconds` by outcome
  - `xteiro_receipts_processed_total` by kind and outcome; `xteiro_receipts` by state (pending, retrying, held, applied, unmatched)
  - `xteiro_clippings_received_total` by kind; `xteiro_annotations_written_total` by mode
  - `xteiro_pull_last_success_seconds` (Unix time) and `xteiro_library_books`

No metric carries a document hash or item key; those go on spans.

### Alerts worth having

- **Pulls stopped:** `time() - xteiro_pull_last_success_seconds > 3600` with `--pull-every 15` (about four missed pulls). The gauge has no series until the first successful pull after a restart, so pair it with `absent(xteiro_pull_last_success_seconds{job="xteiro"})` for an hour, which also covers the server being down. The infra repo's `apps/xteiro/prometheusrule.yaml` has both.
- **Sync writes stuck:** `xteiro_receipts{state="retrying"} > 0` for an hour. Highlights from books xteiro didn't build are `unmatched`, not `retrying`, so they don't fire this.

### Manifest notes

- One replica and the `Recreate` strategy: state is SQLite plus files under `/data`, and locks are per process.
- A ReadWriteOnce volume for `/data`, with `fsGroup: 1000` so the uid-1000 user can write it. It holds the provenance archive, so give it replicas and backups.
- Liveness and readiness probes on `GET /healthcheck` port 8722. Kubernetes ignores the Dockerfile `HEALTHCHECK`.
- Memory: at least 1 GiB limit (a 300-page build peaks around 650 MB).
- Stop the laptop server before the cluster one starts in `--apply` mode, so only one of them writes to Zotero.

## Verified (2026-11-24, Docker 29.8 on macOS)

- `docker build` succeeds; image runs as uid 1000 with data in `/data`.
- `pull` inside the container against the Zotero Web API with no local storage mounted: lists the tag, downloads the PDFs from zotero.org, builds EPUBs (4 papers in ~40 s).
- `serve`: health check goes healthy, OPDS refuses unauthenticated requests and serves the feed and EPUB downloads with Basic auth, covers render with the bundled DejaVu font.
- End to end against the container: a highlight made in the CrossNext simulator synced over KOSync, was matched to its book and mapped to the right PDF words; reading progress recorded. (Dry run; Web API writes were verified separately from the laptop.)
- Idle memory ~55 MB. Building a 300-page book peaks around 650 MB, so give the container at least 1 GB.
