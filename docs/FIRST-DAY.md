# First day with the X4

The simulator tests cover highlight upload and finish reporting. Use the physical reader to check Wi-Fi, panel rendering, page-turn speed, and the full round trip to your Zotero library. Allow 15–20 minutes and record the results in the table below.

## 0. Before you start (laptop)

```sh
uv run xteiro pull                  # library is current
uv run xteiro serve --apply         # leave running; note the laptop's LAN address
ipconfig getifaddr en0              # e.g. 192.168.1.23
```

Set `XTEIRO_SYNC_USER` / `XTEIRO_SYNC_PASSWORD` in `.env` first if you want auth.

## 1. Firmware and font (SD card)

1. Flash CrossNext (`manuelx900/CrossNext`, branch `xteink`) per its README.
2. Copy `out/fonts/Aporetic Serif Math/` to `/fonts/` on the SD card.
3. On the device: **Settings → Reading** → Font Family = *Aporetic Serif Math*, Paragraph Alignment = **Left**.

## 2. Connect

1. **Settings → Connectivity → Wi-Fi**: join your network.
2. **Settings → Connectivity → OPDS Servers**: add `http://<laptop-ip>:8722/opds` (+ user/password).
3. **Settings → Connectivity → CrossPoint Sync**: server `http://<laptop-ip>:8722`, type **Other**, match **Binary**, **Sync Clippings** on, same user/password.
   Use `http://`, not `https://`: the server speaks plain HTTP, and an `https://` URL fills its log with unreadable `400` lines (TLS handshakes).
3a. Optional, **Settings → Connectivity → BookOrbit**: same server (type the `http://` here; BookOrbit turns a bare host into `https://`) and credentials, **Authenticate**, then **Sync on sleep** / **Sync on wake** for automatic progress sync (not highlights).
4. **Settings → System → Home Menu → Show / Hide Menu Items**: hide a row (e.g. Reading Stats or Games), then show **Plugins**. Home holds at most seven rows and all seven are filled by default, so the OPDS entry stays hidden until a slot is free. The row is labelled **OPDS Browser** when plugins are off and **Plugins** when they're on; with plugins on, your OPDS server is the first row inside it.

## 3. Checks

| # | Do | Look for | Result |
|---|---|---|---|
| 1 | Open the OPDS browser: Home → **Plugins** → first row (or Home → **OPDS Browser** if plugins are off) | Does it show *New / By collection / All* and search? | |
| 2 | Download *Modification* and one short paper | Download time; covers show on home and in the library | |
| 3 | Open *Modification*, jump via Contents to chapter 5, page forward 10 times | Seconds to open a chapter; page-turn lag | |
| 4 | Find a page with ∃, ⟨e,t⟩ or ⟦ ⟧ | All glyphs render (no �), size readable | |
| 5 | Find a tree or brace display (e.g. 2.4, example (79)) | Image is legible at panel resolution | |
| 6 | Highlight a sentence (long-press, drag, *Save quote*), then **… → Sync Progress** | `xteiro receipts` shows `applied` and the highlight appears on the selected words in Zotero | |
| 7 | In Zotero, highlight a sentence in the same PDF; sync on the device again | It appears highlighted on the device | |
| 8 | Delete the device highlight from #6 (Quotes list, long-press), sync | With `XTEIRO_DEVICE_DELETES=delete`, gone from Zotero | |
| 9 | Read a few pages, sync | Zotero Extra shows `Xteink-Progress: N%` | |
| 10 | On the short paper, choose **Finish book**, reopen it, and sync | With the default finish settings, `xteiro receipts` shows `finish` as `applied` and the paper has the `xteink-read` tag in Zotero | |
| 11 | General feel: Aporetic Serif at your preferred size | Too wide/narrow? Worth a custom condensed build? | |

## 4. If something goes wrong

- Server side: everything is logged by `xteiro serve`; `curl http://<laptop-ip>:8722/status` shows the last pull/sync.
- Device side: CrossNext writes logs to the SD card (`/.crosspoint/`); copy them off and share.
- For a missing highlight, run `xteiro receipts` against the server’s data directory. A pending receipt shows the last import error. A held receipt came from a dry run or an older database. If there is no receipt for the clip, check the reader’s sync settings and the server log.
