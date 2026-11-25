# First day with the X4

Everything below has been verified in the CrossNext simulator. This list is what only real hardware can answer. Allow 15–20 minutes. Write the results down; they decide what to work on next.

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

## 3. Checks

| # | Do | Look for | Result |
|---|---|---|---|
| 1 | Find the OPDS browser (home menu, or Apps → first row) | Where it lives; does it show *New / By collection / All* and search? | |
| 2 | Download *Modification* and one short paper | Download time; covers show on home and in the library | |
| 3 | Open *Modification*, jump via Contents to chapter 5, page forward 10 times | Seconds to open a chapter; page-turn lag | |
| 4 | Find a page with ∃, ⟨e,t⟩ or ⟦ ⟧ | All glyphs render (no �), size readable | |
| 5 | Find a tree or brace display (e.g. 2.4, example (79)) | Image is legible at panel resolution | |
| 6 | Highlight a sentence (long-press, drag, *Save quote*), then **… → Sync Progress** | Server log shows the mapping; highlight appears in Zotero on the right words | |
| 7 | In Zotero, highlight a sentence in the same PDF; sync on the device again | It appears highlighted on the device | |
| 8 | Delete the device highlight from #6 (Quotes list, long-press), sync | With `XTEIRO_DEVICE_DELETES=delete`, gone from Zotero | |
| 9 | Read a few pages, sync | Zotero Extra shows `Xteink-Progress: N%` | |
| 10 | General feel: Aporetic Serif at your preferred size | Too wide/narrow? Worth a custom condensed build? | |

## 4. If something goes wrong

- Server side: everything is logged by `xteiro serve`; `curl http://<laptop-ip>:8722/status` shows the last pull/sync.
- Device side: CrossNext writes logs to the SD card (`/.crosspoint/`); copy them off and share.
- A highlight that "didn't arrive": check that the EPUB on the device came from the current library (rebuilt books get new document ids; old copies still map via `cache/<attachment>/builds/`).
