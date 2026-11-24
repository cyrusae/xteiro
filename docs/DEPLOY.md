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
- If the device reaches the server under a different name than it calls itself (reverse proxy, port mapping), set `XTEIRO_PUBLIC_URL` so OPDS download links are correct.

## Security

Plain HTTP, intended for a trusted LAN. KOSync sends an MD5 of the password, and OPDS uses Basic auth, so anyone on the network path can replay them. If it's reachable from outside your LAN, put it behind a TLS reverse proxy (Caddy, Traefik) and keep the credentials set. Unset credentials mean **any** username/password is accepted.

## Moving from the laptop

Copy the laptop's `cache/` (provenance, ledgers, `library.json`, `sync.sqlite3`) and `out/library/` into the server's data directory as `data/cache/` and `data/out/library/`. Paths inside `provenance.json` point at the laptop's PDFs; the server rebuilds anything it can't find on the next pull, and the ledgers carry over so nothing is imported twice. Alternatively start fresh: books need to be re-downloaded on the device, since a rebuilt EPUB has a new document id.

## Not yet verified

- The Docker image hasn't been built here yet (Docker wasn't running on the dev machine); the install steps it runs (`uv sync --frozen --no-dev`) were tested outside Docker.
- The Web API path (listing, PDF download, exact-rect highlight creation) is implemented but untested without a key.
