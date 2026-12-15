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

Archived provenance records the absolute PDF path. To keep an existing reader copy usable, make the same PDF bytes available at that path inside the destination runtime, for example through a read-only bind mount. If the paths must change, run `docker compose run --rm xteiro pull --force` and download the rebuilt EPUBs. A normal pull can skip an existing EPUB when its stored metadata is current. A forced rebuild creates provenance for the new build. Old reader copies still need their matching archived provenance and PDF.

## Verified (2026-11-24, Docker 29.8 on macOS)

- `docker build` succeeds; image runs as uid 1000 with data in `/data`.
- `pull` inside the container against the Zotero Web API with no local storage mounted: lists the tag, downloads the PDFs from zotero.org, builds EPUBs (4 papers in ~40 s).
- `serve`: health check goes healthy, OPDS refuses unauthenticated requests and serves the feed and EPUB downloads with Basic auth, covers render with the bundled DejaVu font.
- End to end against the container: a highlight made in the CrossNext simulator synced over KOSync, was matched to its book and mapped to the right PDF words; reading progress recorded. (Dry run; Web API writes were verified separately from the laptop.)
- Idle memory ~55 MB. Building a 300-page book peaks around 650 MB, so give the container at least 1 GB.
