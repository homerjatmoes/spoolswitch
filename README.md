<p align="center"><img src="app/static/icons/icon-192.png" width="96" alt="SpoolSwitch"></p>

# SpoolSwitch

Scan a slot label, scan a spool, done. Spoolman's Location field is the source of truth for
"which spool is in which slot"; the watcher module posts the active slot's spool to each
printer's Moonraker so native Spoolman usage tracking charges the right spool. Optionally keeps
[3D Filament Profiles](https://3dfilamentprofiles.com) (3DFP) in step through its API.

- Stage 1: watcher module, slot QR labels, scan-to-switch web page (Spoolman). Done.
- Stage 2: 3DFP link wizard and sync through the 3DFP API. Done.
- Stage 3 (parked): automatic assignment from box data. The QIDI Box and Creality CFS Lite don't report a
  per-spool tag ID, so there is nothing reliable to match on. `scripts/capture_slots.py` records what a
  printer reports; run it again after firmware updates.

Works with Klipper/Moonraker printers that use Moonraker's Spoolman integration: QIDI (Q2, Plus 5, with QIDI Box)
and Creality (SPARKX i7 with CFS Lite) are built in.

## Deploy (Unraid, Compose Manager Plus)
1. In Compose Manager Plus, add a stack and paste `compose.yaml` from this repo. It builds straight from
   GitHub (`context: https://github.com/homerjatmoes/spoolswitch.git#main`), so nothing needs copying.
   If the repo is private, Docker needs a token: use
   `https://<user>:<token>@github.com/homerjatmoes/spoolswitch.git#main` (read-only fine-grained token).
2. Change the container's `ipv4_address` in `compose.yaml` to a free address on your LAN, outside DHCP.
3. Put `.env` (from `.env.example`) next to the stack's `compose.yaml`. `SPOOLMAN_URL` is required (the app
   won't start without it); set `PUBLIC_URL` to the HTTPS address you will give the reverse proxy.
4. On first start the app writes a starter `/mnt/user/appdata/spoolswitch/config.yaml` (from `app/config.yaml.example`) if none exists. Put your printers' names, aliases and Moonraker IPs in it, then restart the stack.
5. Add a reverse-proxy host for `PUBLIC_URL` -> `http://<SpoolSwitch IP>:8099` (phone camera needs HTTPS).
   The container has its own LAN IP on Unraid's custom network (`br0` in `compose.yaml`). If Spoolman or the
   reverse proxy runs on the Unraid host's own IP, turn on Settings > Docker > "Host access to custom networks",
   or the container and the host can't reach each other.
6. Stop the old `spoolman-watcher` container (this app replaces it; running both just double-posts), then start the stack with a rebuild (`docker compose up -d --build`).
7. Open **Slot Labels** (`PUBLIC_URL/labels`) and print the slot labels (40 x 30 mm, 203 dpi, for Phomemo/Labelife). Downloads: each label as AML (a Labelife label file), PDF or PNG; per printer as one PDF or an AML ZIP; or all labels as one PDF, an AML ZIP or a PNG ZIP. PDFs have one exactly-40 x 30 mm label per page, so Labelife can print them in bulk at 100%. Stick one by each slot.

   ![The slot labels page: one group per printer, each label downloadable as PDF or PNG](docs/labels-page.png)
8. To update after a push to GitHub: rebuild the stack (`docker compose build --no-cache && docker compose up -d`).
   Pages and scripts are served so a normal reload picks up the new version; the version shows under the header.

### Login (optional)
Off until you make the first user under **Account** (top right). From then on, every page and every change needs a device that has signed
in, which stays signed in for 180 days after its last use. Sign in over HTTPS, not the plain `http://` address, so the password isn't sent readable.

- **Authenticator codes** (Google Authenticator, Aegis, 1Password...) can be turned on per user. You get eight recovery codes for a lost phone.
- **Readable without signing in:** `/health`, `/api/state`, `/api/orca/slots` and `/api/export/spools`, so the OrcaSlicer plugin and the
  Thingport tools keep working. They list spools and slots and change nothing. Don't open them to the internet if that matters to you.
- **Locked out?** In the Unraid terminal: `docker exec -it spoolswitch python -m app.auth` sets a new password, turns codes off for a user,
  or turns the login off.
- Users are kept in `auth.db` in the data folder. After five wrong tries for a name, sign-in waits longer after each one, up to 5 minutes.

## Using it

<p>
  <img src="docs/phone-main.png" width="260" alt="Slots tab on a phone: pick a slot, then a spool; each printer's slots show what's loaded">
  &nbsp;
  <img src="docs/phone-confirm-slot.png" width="260" alt="A slot label read by the camera asks for confirmation before it's used">
  &nbsp;
  <img src="docs/phone-confirm-spool.png" width="260" alt="A spool label read by the camera shows the spool's color, weight and location and asks for confirmation">
</p>

<sub>Screenshots from the app running against its test data (`python -m tests.devserver`).</sub>

- Every page has the same header: tabs for **Slots** (switching), **Spools**, **3DFP**, **Slot Labels**, **Spool Labels**, **Tags**, **OrcaSlicer** and **Measure**, the app
  version, and, with a 3DFP key set, this month's API requests left (see below).
- On a phone, use "Add to Home Screen" to get the SpoolSwitch icon and a full-screen app.
- Scan the slot label (or tap the slot), then scan the spool (Spoolman QR `web+spoolman:s-<id>`, or its 3DFP label) or pick it from the list. Order doesn't matter; it applies as soon as both are known and offers Undo.
- The spool currently in that slot goes to `PARK_LOCATION`. `previous` makes it take the incoming spool's old shelf spot.
- A 3DFP label the app hasn't seen asks you to pick the spool once; the code is stored in Spoolman extra field `tdfp_code` and later scans resolve by themselves. (Stage 2's link wizard uses the same field.)
- A slot or spool label read by the **camera** asks "Use this slot" / "Use this spool" first (with the spool's color, weight and where it is now), since labels sit close together on a box or shelf and a neighbor's is easily read by mistake (middle and right pictures). A new 3DFP label asks too. After an answer, the same label is ignored for 8 s, and a frame with several labels in it is skipped. Tapping a slot, picking a spool from the list or typing a code doesn't ask.
- Slot QR codes open `PUBLIC_URL/s/<printer>-<slot>`, so the phone's stock camera app also works: it opens the page with the slot preselected.

## Spools

The **Spools** tab has everything for one spool in one place. Search the list (20 a page, newest first), scan a label's QR code
(a slot's label opens the spool in it) or read a tag, and open a spool to:

- print its label, in either size
- correct its nozzle and bed temperatures (kept on the filament, so for every spool of it) and the weight left (Spoolman only)
- read, write and format its QIDI or Creality tag (in the Android app; a computer gets the QIDI data to copy, or as `.mct`)
- move it to a printer slot (tap it or scan its label), a shelf or a new location. Each change asks first and can be undone
- **archive** it: archived in Spoolman and 0 g in 3DFP at once. **Show archived** lists those, to restore one with its weight
- **delete** it for good, in 3DFP first and then in Spoolman. If 3DFP refuses, nothing is deleted. If another spool has the
  same 3DFP number (a duplicate), the 3DFP spool stays

## Spool labels

The **Spool Labels** tab makes a label for every active spool in Spoolman, in 40 x 30 or 50 x 30 mm: brand logo,
material and type ("PLA+ High Speed"), the manufacturer's color name ("Gray Blue"), color code, temperatures, net weight
and Spoolman's IDs. Each comes as **AML** (open it in the Labelife app on the phone), **PNG** or **PDF**. Tick several
for one PDF with a label per page, or a ZIP of `.aml` files.

- The QR code is Spoolman's own (`WEB+SPOOLMAN:S-<id>`): SpoolSwitch and Spoolman scan it, a phone's camera app doesn't
  open a page from it. 3DFP labels already on spools keep working, so nothing has to be reprinted.
- **Type and color:** Spoolman keeps both in one name. SpoolSwitch splits it with the color name of the linked 3DFP
  spool, else by known type words. If one is wrong, add a text field with the key `label_type` to filaments in Spoolman
  and type the first words of the name that are the type, e.g. `Twinkling` for "Twinkling Gold".
- **Logos** are downloaded when first needed from 3DFP's public
  [filament-profiles](https://github.com/MarksMakerSpace/filament-profiles) repo to `<data>/logos/`. The **Logos**
  section lists every brand among your spools, missing ones first, with **Upload**, **Replace** and **Remove**. An
  uploaded picture (PNG, JPG or WebP) is cleaned up the way that repo asks: black on transparent, trimmed, 400 px wide.
  A wide, one-line logo prints best. You can also put `brand-name.png` in `<data>/logos/` yourself (lowercase, hyphens).
  Eight logos the repo lacks (Make Market, Hobby Lobby, Insignia, 3D Solutech, Smartbuy, YOOPAI, CHCKX, TPOIMNS) ship in `app/logos/`; an
  uploaded logo wins over them, and **Remove** goes back to the bundled one. Logos are their brands' trademarks, used
  only to name the brand on a spool label.
- **Missing temperatures:** looks up nozzle and bed temperatures on 3DFP by the filament's own 3DFP number (the
  `spooldb_filament_id` field, or the linked spool), one API request per filament. It shows what it found and writes to
  Spoolman's filament fields `nozzle_temp` and `bed_temp` only when you press the button. Existing temperatures are kept,
  and the filaments are first saved to `<data>/backups/`.
- **Missing costs:** gives every active spool without a price (its own or its filament's) the `DEFAULT_SPOOL_PRICE`,
  20 unless set otherwise. New spools created from 3DFP get it too. Leave the setting empty to turn this off.

## QIDI Box tags

The **Tags** tab works out what a QIDI Box RFID tag should hold for each spool, so the box can load and dry it as the right
kind of filament and show its color. A QIDI tag is a MIFARE Classic 1K; only block 4 (sector 1, block 0) counts. There are two formats:

- **Exact color** (the default): filament ID, `11`, then the color as RGB. `47 00 11 66 70 4E 00...` is `G` `00` (PETG Basic) in #66704E. Seen working on a Plus 5 and a Q2 (2026-12-28).
- **Closest of 24**, the format on QIDI's own spools: material number, color number, maker (`02 07 00 00...` is material 2, color 7, Generic).

The firmware turns an old material number into the same filament ID, so the slot name, temperatures and drying are the same in both. The switch is on the Tags and
RFID pages, and each device remembers it. Both pages read both formats, and tags in the old one keep working: **Close color** on the Tags page lists those whose color could be better.

The Q2 and Plus 5 look the old numbers up in tables built into their firmware, not in `officiall_filas_list.cfg`, so entries added to that file
don't work on tags. The tables are in `app/qidi_tags.py`. Each spool gets the closest material in them: ABS is written as ABS Rapido, PLA+ as PLA Basic,
PCTG as PETG Basic, nylon as UltraPA. PC as PC/ABS-FR, PVA as PLA Basic (their own numbers, 23 and 47, are read as PLA Basic). The printer calls every tagged spool QIDI.

1. Each spool shows the closest material and its color, or in the old format the nearest of the 24 colors (CIEDE2000; a warning above 20 means it is a poor stand-in).
   A dark olive, green, blue or brown that would come out black gets the green, blue or brown nearest in hue; blacks and charcoals stay black.
   **Change** opens pickers.
2. **Copy hex** and paste it in MIFARE Classic Tool (Write Block, block 4 of sector 1), or download a **.mct** dump
   (a blank tag with block 4 set and factory trailers; import it in MCT and write it. Use it only on tags that still have the factory keys, and leave block 0 alone).
3. **Mark written** stores the bytes in the spool's Spoolman extra field `qidi_tag`. **Rewrite** lists the spools whose tag the printer can't read
   or that hold another material or color.

Chrome's Web NFC can't read or write MIFARE Classic, so the tag itself is written from an Android app.

### Android app and its RFID tab

`android/` is a small Android app: SpoolSwitch in a WebView, plus native functions for tags. Inside the app the **RFID** tab
takes the place of Tags (the menu still opens the Tags page). It has three buttons:

- **Read** shows the spool a tag belongs to, in a box with the spool's color. The tag's serial number is kept in the spool's
  Spoolman field `tag_uid`, so the exact spool comes up. For a tag written before that, pick the spool once.
- **Write** puts the chosen spool on the tag, for a QIDI printer (as on the Tags page) or for a Creality CFS (maker Creality, a
  material code, the exact color). For a multicolor spool, tap the color that goes on the tag; it is remembered in `tag_color`. Until
  then it is the first one that isn't black, white or gray. It reads the tag back to check it and marks the spool in Spoolman (`qidi_tag`, `creality_tag`).
- **Format** makes a tag blank again, also one written as a Creality tag. A tag that holds something is never erased without asking,
  unless it is the chosen spool's own tag of the same kind. A tag holds one kind at a time: a spool that needs both gets two tags.

How it treats a tag:
- Only sectors 1 and 2 are touched. A Creality tag's sector 1 is encrypted and locked with a key worked out from the tag's serial
  number; the method is documented by the community in [DnG-Crafts/K2-RFID](https://github.com/DnG-Crafts/K2-RFID), not by Creality, so a
  printer update could change it. Writing one sets that key; formatting puts the factory key back. The access bits are kept, and checked first.
- A tag with any other key can't be read or formatted, and is left alone. The older Tags page still writes block 4 only.
- The phone's NFC chip must support MIFARE Classic (MIFARE Classic Tool working on it means it does). The camera works in the app too.
- **Get it:** GitHub builds it (`.github/workflows/android.yml`) on every push that touches `android/`, and publishes the APK from `main` as the
  `android-latest` release. Open the repo's Releases page on the phone and download `SpoolSwitch-Tag-Writer_<version>.apk`. Each build is signed with
  a new debug key, so **uninstall the old version first**, then enter your SpoolSwitch address again. Update SpoolSwitch itself before the app.

## Measuring color and TD

The **Measure** tab reads a BIQU AJAX TD1S and saves the filament's TD (transmission distance, for HueForge) and color in Spoolman.

1. Plug the sensor into the computer, open SpoolSwitch through its `https://` address in Chromium, Chrome or Firefox 151 or newer, and press **Connect sensor**. The browser
   asks once; after that the page connects by itself. The server doesn't need the sensor.
2. Push the filament in. Each reading is listed; with several, the median counts. Without the sensor, type the values.
3. Pick the filament and save. TD goes in the filament field `td` (the one the 3DFP import made, or a new one), the date in `td_measured`. The color is written only
   when ticked, because labels, RFID tags and OrcaSlicer use it too, and the sensor can be well off: an olive
   that prints as about #66704E read as #243539, and a pink one as #FFFFFF. **Undo** puts the old values back.

The TD1S is a USB serial device (`e4b2:0045`, `/dev/ttyACM0`), not a keyboard. Linux doesn't let normal users open those at first. Once per computer:

```
echo 'SUBSYSTEM=="tty", ATTRS{idVendor}=="e4b2", ATTRS{idProduct}=="0045", TAG+="uaccess"' | sudo tee /etc/udev/rules.d/70-td1s.rules
sudo udevadm control --reload
```

then unplug the sensor and plug it back in. A browser installed as a Flatpak may also need access to devices.

## 3DFP sync

1. Put your key in the stack's `.env` as `TDFP_API_KEY=3dfp_...` and restart. Never commit it.
2. 3DFP names its printer slots its own way (e.g. "Q2 AMS ... Slot 1"). SpoolSwitch learns each printer's names from
   spools 3DFP has loaded there, to put a new spool in the right slot (Den C = the Den's Slot 3). If none is loaded,
   set `tdfp_slot: "<exact 3DFP name> Slot {n}"` for the printer in `config.yaml`.
3. Open **3DFP sync** (`/link`). It matches 3DFP spools to Spoolman spools by brand, material and color
   (remaining weight tells identical spools apart). Untick wrong pairs, pick or create the rest, press **Link**.

Spoolman keeps the weights and locations; 3DFP is where new spools come from. After linking:
| What | Direction | When |
|---|---|---|
| New spools, with weight, location, nozzle and bed temperatures, full spool size and empty spool weight | 3DFP → Spoolman (vendor/filament created if missing) | next poll, **Sync now**, or at once when you scan the new label |
| Link | Spoolman extra field `tdfp_code` = 3DFP code; 3DFP `external_id` = `spoolman:<id>` | wizard, import, first scan |
| Deleted in 3DFP | Spoolman spool archived | next poll |
| Archived in Spoolman | set to 0 g in 3DFP (3DFP then moves it to Empty) | next poll; at once from the **Spools** tab |
| Restored or deleted on the **Spools** tab | Spoolman and 3DFP (restoring sends the weight and location once) | at once |
| Deleted in Spoolman itself | nothing: it's listed on the 3DFP tab with a **Delete in 3DFP** button | when you press it |

Later weight and location changes are not exchanged, in either direction. Temperatures a filament already has in
Spoolman are kept. If 3DFP has none, the filament shows under **Missing temperatures** on Spool Labels. A new spool
whose 3DFP slot already holds a spool in Spoolman is put on Shelf, and the activity log says so.

Spools already in 3DFP when you ran the wizard are never auto-created; link them in the wizard.

The 3DFP tab opens from the stored data and shows how old it is. **Sync now** asks 3DFP for changes (use it after
adding spools in 3DFP). The **Activity log** is collapsed, and its label turns yellow while it holds a warning or
error from the last 24 hours.

### API requests

3DFP counts requests (HTTP calls), not spools: one list call returns every spool, and one update call carries up
to 50 spools. The quota resets at 00:00 UTC on the 1st. The header shows what 3DFP reports is left this month:
green, yellow from 200 left, red from 10% left.

| What | Requests |
|---|---|
| Poll for changes (`TDFP_POLL_MINUTES`, default 120) | 12 a day at the default |
| **Sync now** | 1 |
| A new spool | 1 to link it, plus 1 if its filament is new or lacks temperatures |
| Archive, restore or delete of a spool that's in 3DFP | 1 |
| Opening any tab, switching slots, printing | 0 |
| Scanning a 3DFP label SpoolSwitch hasn't seen | 1 |
| Looking up missing temperatures (**Spool Labels**, when you press it) | 1 per filament, once |

About 12 a day (370 a month). When the quota runs out, Spoolman and the printers keep working; 3DFP catches up
after the reset.

## Watcher rules (same as active_spool_watcher v2)
- Location `<alias or name> <slot>` (case/space/hyphen-insensitive; 1-4 QIDI, A-D or 1-4 Creality) maps a spool to a slot. Two spools claiming one slot: neither is used, warned once.
- Every printer also has `<alias or name> External` (or `Ext`), the spool holder outside the box, with its own slot label. `external: false` under a printer in
  `config.yaml` hides it. No printer says plainly that it feeds from there, so it counts as active while a print runs, the sensor at the toolhead sees
  filament and the printer has named no box slot since the print started. It's only considered with a spool in it. If a printer's
  report is off, **Use now** on the Slots tab sets it by hand until the printer loads a box slot (or SpoolSwitch restarts).
- Posts to `POST /server/spoolman/spool_id` only when the active slot or its spool changes, or a slot is loaded again, so a manual change in Fluidd isn't overridden each poll.
- Skips printers whose Moonraker Spoolman isn't connected; unmapped/no active slot leaves the current spool alone; transient failures retry quietly.
- `slots_fallback` in `config.yaml` covers slots no spool claims by Location.

## Read-only export for other tools

`GET /api/export/spools` lists the active (not archived) Spoolman spools as
`{"source": "spoolswitch", "version": 1, "spools": [{id, brand, material, name, colors, color_direction, remaining_g, initial_g, location, code}]}`.
`colors` has every color of the filament (several for dual-color, gradient or rainbow spools) as `#RRGGBB`, or
`#RRGGBBAA` for see-through filament (`00` is clear). `color_direction` is `coaxial` (side by side) or
`longitudinal` (one after another, a gradient) for multicolor filament, otherwise `null`. It changes nothing. The Thingport tool [thingport-spoolswitch-shelf](https://github.com/homerjatmoes/thingport-spoolswitch-shelf) syncs its shelf from it.

## Missing colors

**Spool Labels > Missing colors** lists multicolor filaments (dual, rainbow, gradient...) with fewer than two colors in Spoolman, looks the colors up on
3DFP, and writes them after you press the button.

## Dev
`pip install -r requirements-dev.txt && pytest` (fake Spoolman + Moonraker, no network).
`CONFIG_FILE=./config.yaml DATA_DIR=./data python -m app.main`


## OrcaSlicer plugin: load your printer's slots

`orcaslicer-plugins/spoolswitch_slots_<version>_any.py` is a single-file OrcaSlicer 2.5+ plugin, named for uploading to Orca Cloud. To install it without the cloud, first rename the file to `spoolswitch_slots.py` (OrcaSlicer can't load a plugin file with extra dots in its name, and the same name each time replaces the old version), then use Plugins > Install local plugin, pick the file and tick Activate. After installing, open File > Plugins, select SpoolSwitch Slots and set `spoolswitch_url` in its Config tab (plus `printer_map` only if two printers share a preset name, and `auto_run`). The setting is stored per computer.

Run **Plugins > Run > SpoolSwitch Slots: Load printer slots**. It reads `GET /api/orca/slots` (what Spoolman Locations say is in each slot), writes one filament preset per loaded spool (`<Brand> <Name> (SS<id>)`, built on a stock OrcaSlicer profile, with the color, vendor and any settings of your own from Spoolman) into a local bundle `spoolswitch_slots`, reloads it, and assigns the presets to the plate's filament slots for the selected printer. The printer is matched by its Moonraker address, then by name.

The external holder's spool gets a preset too. It's put on the plate only if the plate has a filament slot for it after the box's own (the 5th); otherwise pick its preset yourself.

Limits: the plate must already have as many filament slots as the printer (OrcaSlicer's plugin API can't add slots or set a slot's color; the color comes from the preset). Usage accounting stays with Moonraker/Spoolman: the plugin never books usage.

A QIDI only prints from a slot whose type equals the one in the file, and it knows no PCTG. So a PCTG spool in a QIDI slot gets a preset with type PETG and
PCTG in its name; the rest of the settings stay PCTG's (plugin v0.4.3). To keep PCTG in the file name, run **Plugins > Run > SpoolSwitch Slots: Keep PCTG in
file names** once per computer and restart OrcaSlicer (plugin v0.4.5; v0.4.4 made every changed preset show a cloud sync conflict, which running this in v0.4.5 repairs). In your own process presets it replaces `{filament_type[initial_tool]}` in the Filename format
with the line below, and keeps the old files in `spoolswitch_backups` in OrcaSlicer's user folder. Run it again after making a preset from a stock one.
`{if filament_preset[initial_tool]=~/.*PCTG.*/}PCTG{else}{filament_type[initial_tool]}{endif}`

Automatic run (plugin v0.2.0+; v0.2.1 stops writing cool and engineering plate temperatures): with `auto_run` true (the default, in the Config tab) the plugin loads the slots by itself when you start or open a project and when you switch to a different printer preset, replacing every slot. Set it to false for manual runs only.

### Which stock profile a spool uses

The **OrcaSlicer** tab shows the profile picked for every filament, on the QIDI printers and on the i7s, with the temperatures that result.

1. A name saved in Spoolman (filament fields `orca_profile_qidi` and `orca_profile_i7`) always wins. **Save to Spoolman** writes the picks there.
2. Else the brand's own profile, matched by material and type ("Overture" + "PLA" + "Matte" is Overture Matte PLA). The plugin takes the version tuned
   for the printer where OrcaSlicer has one.
3. Else a stand-in from `app/orca_rules.yaml`, which differs per kind of printer. To change one, put those lines in `orca_rules.yaml` in the data folder and restart.

**Own settings** are optional filament fields for nozzle, each bed plate, the chamber, the part cooling fans, the max flow
(max volumetric speed), flow ratio, pressure advance and the highest nozzle temperature (some printers, like the i7, heat to it while purging); one that is filled in wins on every printer. **Fan, fastest** at 0 turns every part cooling fan off, also on overhangs. Max flow and pressure advance are
left out when OrcaSlicer's printer has a nozzle under 0.4 mm, which keeps the stock values. Spoolman's
Extruder temp and Bed temp count too. On the QIDI printers the chamber temperature comes from the rules when the profile has none,
since OrcaSlicer's any-printer profiles never set it. The list of stock profiles is `app/orca_catalog.json`, made from OrcaSlicer 2.5.5 by
`scripts/build_orca_catalog.py`. Needs plugin v0.4.0, v0.4.2 for fans and flow, and v0.4.6 for the last three; older versions keep working as before.
