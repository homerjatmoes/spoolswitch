<p align="center"><img src="app/static/icons/icon-192.png" width="96" alt="SpoolSwitch"></p>

# SpoolSwitch - stage 1

Scan a slot label, scan a spool, done. Spoolman's Location field is the source of truth for
"which spool is in which slot"; the watcher module posts the active slot's spool to each
printer's Moonraker so native Spoolman usage tracking charges the right spool.

- Stage 1: watcher module, slot QR labels, scan-to-switch web page (Spoolman).
- Stage 2: 3D Filament Profiles (3DFP) link wizard and sync through the 3DFP API.
- Stage 3 (later): automatic assignment from box data, NFC readers.

## Deploy (Unraid, Compose Manager Plus)
1. In Compose Manager Plus, add a stack and paste `compose.yaml` from this repo. It builds straight from
   GitHub (`context: https://github.com/homerjatmoes/spoolswitch.git#main`), so nothing needs copying.
   If the repo is private, Docker needs a token: use
   `https://<user>:<token>@github.com/homerjatmoes/spoolswitch.git#main` (read-only fine-grained token).
2. On first start the app writes a starter `/mnt/user/appdata/spoolswitch/config.yaml` (from `app/config.yaml.example`) if none exists. Check the printer IPs and aliases in it, then restart the stack.
3. Put `.env` (from `.env.example`) next to the stack's `compose.yaml` and set `PUBLIC_URL` to the HTTPS address you will give the reverse proxy.
4. Add a reverse-proxy host for `PUBLIC_URL` -> `http://<SpoolSwitch IP>:8099` (phone camera needs HTTPS).
   The container has its own LAN IP on Unraid's custom network (`br0` in `compose.yaml`). If Spoolman or the
   reverse proxy runs on the Unraid host's own IP, turn on Settings > Docker > "Host access to custom networks",
   or the container and the host can't reach each other.
5. Stop the old `spoolman-watcher` container (this app replaces it; running both just double-posts), then start the stack with a rebuild (`docker compose up -d --build`).
6. Open `PUBLIC_URL/labels` and print the slot labels (40 x 30 mm, 203 dpi, for Phomemo/Labelife). Downloads: each label as PDF or PNG, one PDF per printer, or one PDF of all labels. PDFs have one exactly-40 x 30 mm label per page, so Labelife can print them in bulk at 100%. Stick one by each slot.

   ![The slot labels page: one group per printer, each label downloadable as PDF or PNG](docs/labels-page.png)
7. To update after a push to GitHub: `docker compose build --no-cache && docker compose up -d`.

No login: keep it LAN-only or behind your proxy's auth.

## Using it

<p>
  <img src="docs/phone-main.png" width="300" alt="Main page on a phone: pick a slot, then a spool; each printer's slots show what's loaded">
  &nbsp;
  <img src="docs/phone-confirm-slot.png" width="300" alt="A slot label read by the camera asks for confirmation before it's used">
</p>

<sub>Screenshots from the app running against its test data (`python -m tests.devserver`).</sub>

- On a phone, use "Add to Home Screen" to get the SpoolSwitch icon and a full-screen app.
- Scan the slot label (or tap the slot), then scan the spool (Spoolman QR `web+spoolman:s-<id>`, or its 3DFP label) or pick it from the list. Order doesn't matter; it applies as soon as both are known and offers Undo.
- The spool currently in that slot goes to `PARK_LOCATION`. `previous` makes it take the incoming spool's old shelf spot.
- A 3DFP label the app hasn't seen asks you to pick the spool once; the code is stored in Spoolman extra field `tdfp_code` and later scans resolve by themselves. (Stage 2's link wizard uses the same field.)
- A slot or spool label read by the **camera** asks "Use this slot" / "Use this spool" first (with the spool's color, weight and where it is now), since labels sit close together on a box or shelf and a neighbor's is easily read by mistake (right picture). A new 3DFP label asks too. After an answer, the same label is ignored for 8 s, and a frame with several labels in it is skipped. Tapping a slot, picking a spool from the list or typing a code doesn't ask.
- Slot QR codes open `PUBLIC_URL/s/<printer>-<slot>`, so the phone's stock camera app also works: it opens the page with the slot preselected.

## 3DFP sync (stage 2)
1. Put your key in the stack's `.env` as `TDFP_API_KEY=3dfp_...` and restart. Never commit it.
2. Your 3DFP printers keep their AMS-style slots (e.g. "Q2 AMS ... Slot 1"). SpoolSwitch learns each printer's
   3DFP slot names from spools 3DFP already has loaded there and shows the result under **Slot mapping** on
   `/link` (Den C = the Den's Slot 3). A printer with nothing loaded in 3DFP isn't mapped and is never written to:
   load one spool into it in 3DFP and press **Sync now**, or set `tdfp_slot: "<exact 3DFP name> Slot {n}"` for
   it in `config.yaml`. Shelf names you use in Spoolman (other than "Shelf") must exist in 3DFP My Locations.
3. Open **3DFP sync** (`/link`). It matches 3DFP spools to Spoolman spools by brand, material and color
   (remaining weight tells identical spools apart). Untick wrong pairs, pick or create the rest, press **Link**.

What stays in step after that:
| What | Direction | When |
|---|---|---|
| Link | Spoolman extra field `tdfp_code` = 3DFP code; 3DFP `external_id` = `spoolman:<id>` | wizard, first scan |
| Location | both ways, changes only | switches/undo push at once; 3DFP Quick Scan moves arrive at the next poll; edits made in Spoolman are pushed after each poll. A location that merely differs is never "corrected" (linking writes no locations); use **Copy printer slots → 3DFP** on `/link` to make 3DFP's slots match Spoolman |
| Remaining weight | Spoolman → 3DFP (absolute grams); a weight you correct in 3DFP → Spoolman | push ~90 s after each print ends, plus daily; 3DFP corrections at the next poll |
| New spools | 3DFP → Spoolman (vendor/filament created if missing) | next poll, or at once when you scan the new label |
| Deleted in 3DFP | Spoolman spool archived | next poll |
| Archived in Spoolman | set to 0 g in 3DFP (3DFP then moves it to Empty) | next poll |

Spools already in 3DFP when you ran the wizard are never auto-created; link them in the wizard.
Request use: one call per poll plus one per batch of up to 50 changes (switch, weights). At the default
2-hour poll that's a few hundred calls a month; the status card on `/link` counts them.

## Watcher rules (same as active_spool_watcher v2)
- Location `<alias or name> <slot>` (case/space/hyphen-insensitive; 1-4 QIDI, A-D or 1-4 Creality) maps a spool to a slot. Two spools claiming one slot: neither is used, warned once.
- Posts to `POST /server/spoolman/spool_id` only when the active slot or its spool changes, so a manual change in Fluidd isn't overridden each poll.
- Skips printers whose Moonraker Spoolman isn't connected; unmapped/no active slot leaves the current spool alone; transient failures retry quietly.
- `slots_fallback` in `config.yaml` covers slots no spool claims by Location.

## Dev
`pip install -r requirements-dev.txt && pytest` (fake Spoolman + Moonraker, no network).
`CONFIG_FILE=./config.yaml DATA_DIR=./data python -m app.main`

## Read-only export for other tools

`GET /api/export/spools` lists the active (not archived) Spoolman spools as
`{"source": "spoolswitch", "version": 1, "spools": [{id, brand, material, name, colors, remaining_g, initial_g, location, code}]}`.
It changes nothing. The Thingport tool [thingport-spoolswitch-shelf](https://github.com/homerjatmoes/thingport-spoolswitch-shelf) syncs its shelf from it.
