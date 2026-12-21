#!/usr/bin/env python3
"""Record what a printer's Moonraker reports while you swap spools (SpoolSwitch stage 3 test).

Standard library only, so it runs anywhere with Python 3.8+ (your PC, the Unraid terminal).
It never writes to the printer: it only reads. Leave it running, then do the swaps below.

    python3 capture_slots.py --host 192.168.1.xx --name q2

What to do while it runs (about 5 minutes per printer, one script per printer):
  1. Wait for the first "BASELINE" print.
  2. Take a spool WITH an RFID tag out of one slot and put it back (or load it in an empty slot).
  3. Put in a spool WITHOUT a tag (a plain 3DFP-labeled one) in a different slot.
  4. Press Ctrl+C. Send me the .jsonl file it wrote (it is also printed on screen).

Nothing here is secret, but it does include your printer's object names and the filament
names it reads from tags. Skim it before sharing if you want.
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Object names worth watching. Everything else (temperatures, motion, fans) is noise here.
WANT = re.compile(r"box|filament|ams|cfs|slot|rfid|nfc|tag|mmu|spool|print_stats|save_variables|"
                  r"gcode_macro .*(box|filament|slot|rfid|cfs|load|unload|feed)", re.I)
# Objects that change constantly and would drown the log.
NOISE = re.compile(r"^(heater_bed|extruder\d*|fan|heater_fan|controller_fan|temperature_|toolhead|motion_report|"
                   r"gcode_move|idle_timeout|display_status|webhooks|mcu|system_stats|virtual_sdcard|"
                   r"exclude_object|bed_mesh|stepper_enable|pause_resume|screws_tilt|manual_probe)", re.I)


def get(base, path, params=None, timeout=6):
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def flatten(value, prefix=""):
    """{'a': {'b': 1}} -> {'a.b': 1}; lists keep their index."""
    out = {}
    if isinstance(value, dict):
        for k, v in value.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out.update(flatten(v, f"{prefix}[{i}]"))
    else:
        out[prefix] = value
    return out


def pick_objects(base, show_all):
    names = get(base, "/printer/objects/list")["result"]["objects"]
    if show_all:
        return [n for n in names if not NOISE.match(n)], names
    return [n for n in names if WANT.search(n) and not NOISE.match(n)], names


def snapshot(base, objects):
    snap = {}
    if objects:
        params = {o: "" for o in objects}
        snap.update(get(base, "/printer/objects/query", params)["result"]["status"])
    for key, path in (("_spoolman_status", "/server/spoolman/status"),
                      ("_spoolman_spool_id", "/server/spoolman/spool_id")):
        try:
            snap[key] = get(base, path).get("result")
        except Exception as e:  # Moonraker without the Spoolman component answers 404
            snap[key] = f"unavailable ({type(e).__name__})"
    return flatten(snap)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="printer IP or hostname")
    ap.add_argument("--port", type=int, default=7125, help="Moonraker port (default 7125)")
    ap.add_argument("--name", default="printer", help="label used in the output file name")
    ap.add_argument("--interval", type=float, default=1.5, help="seconds between polls (default 1.5)")
    ap.add_argument("--all", action="store_true", help="watch every object except the noisy ones")
    ap.add_argument("--out", help="output file (default capture-<name>-<time>.jsonl)")
    a = ap.parse_args()

    base = f"http://{a.host}:{a.port}"
    out = a.out or f"capture-{a.name}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    try:
        objects, every = pick_objects(base, a.all)
    except Exception as e:
        sys.exit(f"Could not reach Moonraker at {base}: {e}")

    print(f"Connected to {base}. {len(every)} objects exist; watching {len(objects)}:")
    for o in objects:
        print(f"   {o}")
    if not objects:
        print("   (none matched; re-run with --all)")
    print(f"Writing {out}. Press Ctrl+C when finished.\n")

    f = open(out, "w", encoding="utf-8")

    def log(kind, **data):
        rec = {"t": round(time.time(), 2), "kind": kind, **data}
        f.write(json.dumps(rec) + "\n")
        f.flush()

    log("objects", all=every, watched=objects)
    last = snapshot(base, objects)
    log("baseline", values=last)
    print("BASELINE")
    for k in sorted(last):
        print(f"   {k} = {last[k]!r}")
    print("\nNow swap spools. Changes appear below.\n")

    errors = 0
    try:
        while True:
            time.sleep(a.interval)
            try:
                cur = snapshot(base, objects)
                errors = 0
            except (urllib.error.URLError, OSError, ValueError) as e:
                errors += 1
                if errors in (1, 10):
                    print(f"[{time.strftime('%H:%M:%S')}] poll failed ({e}); retrying")
                continue
            changes = {k: (last.get(k), cur.get(k)) for k in set(last) | set(cur) if last.get(k) != cur.get(k)}
            if changes:
                stamp = time.strftime("%H:%M:%S")
                print(f"[{stamp}] {len(changes)} change(s)")
                for k in sorted(changes):
                    print(f"   {k}: {changes[k][0]!r} -> {changes[k][1]!r}")
                log("change", changes={k: {"from": v[0], "to": v[1]} for k, v in changes.items()})
                last = cur
    except KeyboardInterrupt:
        pass
    log("end", final=last)
    f.close()
    print(f"\nDone. Send me: {out}")


if __name__ == "__main__":
    main()
