# /// script
# requires-python = ">=3.11"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "SpoolSwitch Slots"
# description = "Load the spools SpoolSwitch says are in your printer's slots into OrcaSlicer's filament slots"
# author = "homerjatmoes"
# version = "0.4.6"
# ///
"""SpoolSwitch Slots: an OrcaSlicer plugin (needs OrcaSlicer 2.5 or newer).

Plugins > Run > "SpoolSwitch Slots: Load printer slots":
  1. asks SpoolSwitch (GET /api/orca/slots) which spool sits in each slot of each printer,
  2. writes one filament preset per loaded spool into a local preset bundle called "spoolswitch_slots" and reloads
     it. Each is built on the stock OrcaSlicer profile SpoolSwitch names for that spool and printer, with the color
     and any settings filled in in Spoolman on top,
  3. puts those presets into the plate's filament slots for the printer that is selected in OrcaSlicer.

Plugins > Run > "SpoolSwitch Slots: Keep PCTG in file names": run once per computer, then restart OrcaSlicer. A PCTG
spool in a QIDI slot has type PETG, so {filament_type[initial_tool]} in a file name would say PETG. This changes that part
of the "Filename format" in your own process presets to say PCTG for it. The old files are kept in spoolswitch_backups.

The printer is matched by its Moonraker address (the preset's print_host against `host` in SpoolSwitch's
config), then by name. Settings (SpoolSwitch address etc.) are in OrcaSlicer: File > Plugins, select
SpoolSwitch Slots, Config tab.
Usage accounting stays with Moonraker's own Spoolman support: this plugin never books usage.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ---- settings: edited in OrcaSlicer (File > Plugins > SpoolSwitch Slots > Config) ----------------------------
DEFAULT_CONFIG = {
    "spoolswitch_url": "http://spoolswitch.local:8099",   # your SpoolSwitch address
    # Only needed if matching by address and name picks the wrong printer: part of the OrcaSlicer printer
    # preset name -> SpoolSwitch alias, e.g. {"SPARKX i7": "Den"}.
    "printer_map": {},
    # Run by itself when a project is started or opened and when you switch printer presets (every slot is
    # replaced; pick your colors afterwards). The manual Plugins > Run action always works.
    "auto_run": True,
}
# -------------------------------------------------------------------------------------------------------------

BUNDLE = "spoolswitch_slots"
PREFIX = f"_local/{BUNDLE}/"
TIMEOUT = 8.0
PLATES = ("supertack_plate_temp", "cool_plate_temp", "textured_cool_plate_temp", "eng_plate_temp", "hot_plate_temp",
          "textured_plate_temp")
# The only settings taken from SpoolSwitch.
SETTINGS = {"nozzle_temperature", "nozzle_temperature_initial_layer", "chamber_temperature", "chamber_minimal_temperature",
            "activate_chamber_temp_control", "fan_min_speed", "fan_max_speed", "overhang_fan_speed", "internal_bridge_fan_speed",
            "support_material_interface_fan_speed", "ironing_fan_speed", "additional_cooling_fan_speed",
            "filament_max_volumetric_speed", "filament_flow_ratio", "pressure_advance", "enable_pressure_advance",
            "nozzle_temperature_range_high", *PLATES, *(p + "_initial_layer" for p in PLATES)}


# Tuned with a 0.4 nozzle: left out for a smaller one.
NOZZLE_BOUND = {"filament_max_volumetric_speed", "pressure_advance", "enable_pressure_advance"}


# ---- pure logic (no OrcaSlicer needed; tested outside it) -------------------------------------------------------

def norm(text: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def host_of(value: object) -> str:
    """The bare host of a print_host / SpoolSwitch host value ('192.168.2.170:7125', 'http://q2.lan/')."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "//" not in text:
        text = "//" + text
    return (urllib.parse.urlsplit(text).hostname or "").lower()


def match_printer(printers: list[dict], preset_name: str, print_host: str, mapping: dict | None = None) -> dict | None:
    """The SpoolSwitch printer for the selected OrcaSlicer printer, or None when none or several fit."""
    host = host_of(print_host)
    if host:
        hit = [p for p in printers if host_of(p.get("host")) == host]
        if len(hit) == 1:
            return hit[0]
    name = norm(preset_name)
    for part, alias in (mapping or {}).items():
        if norm(part) and norm(part) in name:
            hit = [p for p in printers if norm(p.get("alias")) == norm(alias) or norm(p.get("name")) == norm(alias)]
            if len(hit) == 1:
                return hit[0]
    hit = [p for p in printers if any(n and (n in name) for n in (norm(p.get("alias")), norm(p.get("name"))))]
    return hit[0] if len(hit) == 1 else None


def spool_label(slot: dict) -> str:
    return " ".join(x for x in (slot.get("brand"), slot.get("name") or slot.get("material")) if x).strip() or "Spool"


def preset_name(slot: dict) -> str:
    """Stable per spool, so a re-run updates the same preset: '<Brand> <Name> (SS12)'. A spool printed as another type
    has its own in the name ("3D-Fuel Blue PCTG (SS12)"), where OrcaSlicer's file name format can find it."""
    label, own = spool_label(slot), str(slot.get("material") or "").strip().upper()
    if slot.get("print_type") and own not in label:
        label = f"{label} {own}"
    clean = re.sub(r'[\\/:*?"<>|]+', " ", label)
    clean = re.sub(r"\s+", " ", clean).strip()
    return f"{clean} (SS{slot['spool_id']})"


def _num(value: object) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _fmt(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else str(round(v, 3))


def small_nozzle(value: object) -> bool:
    """Under 0.4 mm, from OrcaSlicer's nozzle_diameter ("0.4", "0.4,0.4" or a list)."""
    sizes = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(value or ""))]
    return bool(sizes) and min(sizes) < 0.39


def build_preset(slot: dict, parent: str, own_flow: bool = True) -> dict:
    """The preset JSON for one loaded spool. Values are lists of strings, as OrcaSlicer stores them.
    own_flow False: keep the stock profile's max flow and pressure advance. Spoolman's are meant for a 0.4 nozzle."""
    name = preset_name(slot)
    colors = slot.get("colors") or []
    colour = "#" + colors[0].lstrip("#")[:6] if colors else "#808080"
    preset = {
        "type": "filament", "name": name, "from": "User", "instantiation": "true", "inherits": parent,
        "version": "1.0.0",
        # Empty means every printer: the same spool preset serves whichever printer the plate uses.
        "compatible_printers": [], "compatible_printers_condition": "",
        "filament_settings_id": [name], "default_filament_colour": [colour], "filament_colour": [colour],
    }
    if slot.get("brand"):
        preset["filament_vendor"] = [slot["brand"]]
    if slot.get("print_type"):         # the QIDIs only print from a slot whose type equals the file's, and know no PCTG
        preset["filament_type"] = [slot["print_type"]]
    settings = slot.get("settings")
    nozzle, bed = _num(slot.get("nozzle_temp")), _num(slot.get("bed_temp"))
    if isinstance(settings, dict):     # SpoolSwitch 1.7 and newer; 0 is a real value here (a cold chamber)
        preset.update({k: [str(v)] for k, v in settings.items() if k in SETTINGS and isinstance(v, (int, float))
                       and (own_flow or k not in NOZZLE_BOUND)})
        nozzle = bed = None            # already among the settings
    if nozzle:
        preset["nozzle_temperature"] = [_fmt(nozzle)]
        preset["nozzle_temperature_initial_layer"] = [_fmt(nozzle)]
    if bed:
        # Smooth and textured PEI only. Cool and engineering plates keep the base preset's values.
        for key in ("hot_plate_temp", "hot_plate_temp_initial_layer", "textured_plate_temp",
                    "textured_plate_temp_initial_layer"):
            preset[key] = [_fmt(bed)]
    for key, field in (("filament_density", "density"), ("filament_diameter", "diameter")):
        v = _num(slot.get(field))
        if v:
            preset[key] = [_fmt(v)]
    return preset


def pick_parent(material: str, candidates: list[dict]) -> str | None:
    """A system filament preset of this material for the parent. candidates: {name, type, compatible}.
    Prefers one compatible with the selected printer, then a 'Generic' one."""
    want = norm(material)
    pool = [c for c in candidates if norm(c.get("type")) == want] or \
           [c for c in candidates if want and norm(c.get("type")).startswith(want)]
    if not pool:
        return None
    pool.sort(key=lambda c: (not c.get("compatible"), "generic" not in c["name"].lower(), len(c["name"])))
    return pool[0]["name"]


def pick_profile(slot: dict, printer: dict, candidates: list[dict], selected: bool = True) -> str | None:
    """The version of the stock profile SpoolSwitch named ("PolyLite ABS") that suits this printer:
    "PolyLite ABS @Qidi Q2 0.4 nozzle", else the any-printer "PolyLite ABS @System". None if OrcaSlicer lacks it.
    selected: whether this is the printer selected in OrcaSlicer, the one `compatible` is about."""
    want = str(slot.get("profile") or "").strip().lower()
    if not want:
        return None
    pool = [c for c in candidates if c["name"].split(" @")[0].strip().lower() == want]
    if not pool:
        return None
    # For a printer that isn't selected, the model in its name decides ("Q2", "i7").
    words = {w for w in re.findall(r"[a-z0-9]+", str(printer.get("name") or "").lower()) if len(w) > 1 or w.isdigit()}
    fits = lambda c: len(words & set(re.findall(r"[a-z0-9]+", c["name"].split(" @", 1)[-1].lower())))
    pool.sort(key=lambda c: (selected and not c.get("compatible"), -fits(c), "@system" not in c["name"].lower(),
                             "0.4" not in c["name"], len(c["name"])))
    return pool[0]["name"]


def parent_for(slot: dict, printer: dict, candidates: list[dict], selected: bool = True) -> tuple[str | None, str]:
    """(the preset to build on, a note if it isn't the one SpoolSwitch named)."""
    name = pick_profile(slot, printer, candidates, selected)
    if name:
        return name, ""
    # Presets not ticked in OrcaSlicer's filament list only serve when named.
    name = pick_parent(slot.get("material", ""), [c for c in candidates if c.get("visible", True)])
    wanted = slot.get("profile")
    return name, f"slot {slot.get('label')}: OrcaSlicer has no \"{wanted}\", used {name}" if wanted and name else ""


def plan_slots(printer: dict, plate_slots: int, candidates: list[dict]) -> tuple[list[tuple[int, dict, str]], list[str]]:
    """[(plate slot 1-based, spool slot, parent preset)] and notes about what could not be placed."""
    plan, notes = [], []
    for s in printer.get("slots", []):
        n = s["slot"] + 1
        if s.get("spool_id") is None:
            if s.get("conflict"):
                notes.append(f"slot {s.get('label', n)}: several spools claim it {s['conflict']}")
            continue
        if n > plate_slots:
            notes.append(f"slot {s.get('label', n)}: the plate has only {plate_slots} filament slot(s)")
            continue
        parent, note = parent_for(s, printer, candidates)
        if note:
            notes.append(note)
        if not parent:
            notes.append(f"slot {s.get('label', n)}: no system preset for material {s.get('material') or '?'}")
            continue
        plan.append((n, s, parent))
    return plan, notes


def write_bundle(root: Path, folder: str, presets: dict[str, dict]) -> Path:
    """Make <root>/user/<folder>/_local/spoolswitch_slots hold exactly these presets (by name)."""
    target = root / "user" / folder / "_local" / BUNDLE
    filament = target / "filament"
    filament.mkdir(parents=True, exist_ok=True)
    keep = set()
    for name, preset in presets.items():
        file = filament / (re.sub(r'[\\/:*?"<>|]+', "_", name) + ".json")
        keep.add(file.name)
        with open(file, "w", encoding="utf-8") as handle:
            json.dump(preset, handle, indent=2, ensure_ascii=False)
    for old in filament.glob("*.json"):
        if old.name not in keep:
            old.unlink()
    with open(target / "bundle_metadata.json", "w", encoding="utf-8") as handle:
        json.dump({"id": BUNDLE, "name": "SpoolSwitch Slots", "version": "0.4.6"}, handle, indent=2)
    return target


TYPE_IN_NAME = "{filament_type[initial_tool]}"
PCTG_IN_NAME = "{if filament_preset[initial_tool]=~/.*PCTG.*/}PCTG{else}" + TYPE_IN_NAME + "{endif}"


def keep_pctg(preset: str) -> str:
    """The text of a process preset with the filament type in its file name format able to say PCTG. Only that part
    changes; a preset that has it already, or names files another way, comes back as it was."""
    def fix(m: re.Match) -> str:
        return m.group(0) if PCTG_IN_NAME in m.group(0) else m.group(0).replace(TYPE_IN_NAME, PCTG_IN_NAME)
    return re.sub(r'"filename_format"\s*:\s*"(?:[^"\\]|\\.)*"', fix, preset)


def info_value(info: str, key: str) -> str:
    return (re.search(rf"(?m)^{key}[ \t]*=[ \t]*(.*?)[ \t]*$", info) or [None, ""])[1]


def mark_for_sync(info: str) -> str:
    """A preset's .info text, marked as a save in OrcaSlicer would. updated_time stays: it names the cloud version the
    preset came from, and any other value makes the cloud refuse the upload as a conflict. A preset that was never
    uploaded, or has a sync waiting, is left alone."""
    if info_value(info, "setting_id") in ("", "null") or info_value(info, "sync_info"):
        return info
    return re.sub(r"(?m)^sync_info[ \t]*=.*$", "sync_info = update", info)


def undo_bump(info: str, before: str) -> str:
    """Plugin 0.4.4 added 1 to updated_time, so OrcaSlicer reported a sync conflict at every start. This puts back the
    time from `before`, the .info saved ahead of that change. A preset synced since then has another time: left alone."""
    old, now = info_value(before, "updated_time"), info_value(info, "updated_time")
    if not (old.isdigit() and now.isdigit() and int(now) == int(old) + 1) or info_value(info, "setting_id") != info_value(before, "setting_id"):
        return info
    info = re.sub(r"(?m)^updated_time[ \t]*=.*$", f"updated_time = {old}", info)
    return re.sub(r"(?m)^sync_info[ \t]*=.*$", "sync_info = update", info)


def _replace(file: Path, text: str) -> None:
    temp = file.with_name(file.name + ".tmp")
    temp.write_bytes(text.encode("utf-8"))
    os.replace(temp, file)


def _back_up(file: Path, user: Path, backup: Path) -> None:
    copy = backup / file.relative_to(user)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(file.read_bytes())


def fix_conflicts(user: Path) -> list[str]:
    """Runs undo_bump on every preset 0.4.4 changed in one account's folder. Returns the names repaired."""
    fixed, backups = [], user / "spoolswitch_backups"
    target = backups / (time.strftime("%Y%m%d-%H%M%S") + "-sync")
    for before in sorted(backups.glob("*/process/**/*.info")):
        info = user / before.relative_to(backups / before.relative_to(backups).parts[0])
        if not info.is_file():
            continue
        old = info.read_bytes().decode("utf-8")
        new = undo_bump(old, before.read_bytes().decode("utf-8"))
        if new != old:
            _back_up(info, user, target)
            _replace(info, new)
            fixed.append(info.stem)
    return fixed


def fix_file_names(user: Path) -> tuple[list[str], int, int]:
    """Runs keep_pctg on every process preset in one account's folder. (names changed, already right, others)."""
    changed, right, others = [], 0, 0
    backup = user / "spoolswitch_backups" / time.strftime("%Y%m%d-%H%M%S")
    for file in sorted((user / "process").rglob("*.json")):
        old = file.read_bytes().decode("utf-8")
        new = keep_pctg(old)
        if new == old:
            right, others = (right + 1, others) if PCTG_IN_NAME in old else (right, others + 1)
            continue
        json.loads(new)                 # never leave a preset OrcaSlicer can't read
        info = file.with_suffix(".info")
        for f in (file, info):
            if f.is_file():
                _back_up(f, user, backup)
        _replace(file, new)
        if info.is_file():
            _replace(info, mark_for_sync(info.read_bytes().decode("utf-8")))
        changed.append(file.stem)
    return changed, right, others


def parse_config(text: object) -> dict:
    """The saved config merged over the defaults; a bad or empty saved value gives the defaults."""
    cfg = dict(DEFAULT_CONFIG)
    try:
        saved = json.loads(text) if isinstance(text, (str, bytes)) and text else {}
    except ValueError:
        saved = {}
    if isinstance(saved, dict):
        cfg.update({k: v for k, v in saved.items() if k in DEFAULT_CONFIG and v is not None})
    if not isinstance(cfg["printer_map"], dict):
        cfg["printer_map"] = {}
    cfg["spoolswitch_url"] = str(cfg["spoolswitch_url"] or "").strip()
    return cfg


def fetch_slots(base: str) -> list[dict]:
    if not base or base == DEFAULT_CONFIG["spoolswitch_url"]:
        raise RuntimeError("Set the SpoolSwitch address: File > Plugins > SpoolSwitch Slots > Config > spoolswitch_url")
    req = urllib.request.Request(base.rstrip("/") + "/api/orca/slots", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 (address is the user's own SpoolSwitch)
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("printers") or []


# ---- OrcaSlicer side --------------------------------------------------------------------------------------------

try:
    import orca  # provided by OrcaSlicer 2.5+
except ImportError:  # running outside OrcaSlicer (tests)
    orca = None

_snap: dict = {}


def _first(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


def orca_root() -> Path | None:
    """OrcaSlicer's data folder: the parent of orca_plugins that holds system/."""
    for parent in Path(__file__).resolve().parents:
        if parent.name == "orca_plugins":
            return parent.parent if (parent.parent / "system").is_dir() else None
    return None


def account_folder(bundle, root: Path | None) -> str:
    """The signed-in account's preset folder, read from where a user preset is stored; '' when unknown."""
    if not root:
        return ""
    for coll in (bundle.filaments, bundle.prints, bundle.printers):
        for i in range(coll.size()):
            try:
                parts = Path(coll.preset(i).file or "").relative_to(root / "user").parts
            except ValueError:
                continue
            if len(parts) > 1:
                return parts[0]
    return ""


def nozzle_is_small(bundle) -> bool:
    try:
        return small_nozzle(bundle.full_config_value("nozzle_diameter"))
    except Exception:      # not worth failing the whole run over
        return False


def take_snapshot() -> dict | None:
    """What the run needs from OrcaSlicer's presets. Must be called where presets may be read (the UI thread)."""
    try:
        bundle = orca.host.preset_bundle()
        fil = bundle.filaments
        cands = []
        for i in range(fil.size()):
            p = fil.preset(i)
            if p.is_system:     # also those not ticked in the filament list: a preset can be built on them
                cands.append({"name": str(p.name), "visible": bool(p.is_visible), "type": _first(p.config_value("filament_type")),
                              "compatible": bool(getattr(p, "is_compatible", True))})
        _snap.update(
            printer=str(getattr(bundle.printers.selected_preset(), "name", "") or ""),
            host=str(bundle.full_config_value("print_host") or ""),
            small_nozzle=nozzle_is_small(bundle),
            plate_slots=len(bundle.current_filament_preset_names()),
            candidates=cands, folder=account_folder(bundle, orca_root()))
        return _snap
    except Exception:
        return None


def run(cfg: dict) -> str:
    snap = dict(_snap) or dict(take_snapshot() or {})
    if not snap:
        raise RuntimeError("OrcaSlicer's presets weren't read yet: pick a printer or filament once, then run again")
    printers = fetch_slots(cfg["spoolswitch_url"])
    printer = match_printer(printers, snap["printer"], snap["host"], cfg["printer_map"])
    if printer is None:
        raise RuntimeError(f"Could not tell which SpoolSwitch printer '{snap['printer']}' is "
                           f"(SpoolSwitch has: {', '.join(p['alias'] for p in printers)}). Set printer_map in the plugin's Config.")
    plan, notes = plan_slots(printer, snap["plate_slots"], snap["candidates"])

    # One preset per spool loaded in ANY printer, so another printer's plate works too; presets for spools that
    # left their slots are removed on the next run.
    presets = {}
    for p in printers:
        for s in p.get("slots", []):
            if s.get("spool_id") is None:
                continue
            parent, _ = parent_for(s, p, snap["candidates"], p is printer)
            if parent:
                presets[preset_name(s)] = build_preset(s, parent, own_flow=not snap.get("small_nozzle"))
    root = orca_root()
    if not root:
        raise RuntimeError("Could not find OrcaSlicer's data folder")
    folders = [snap["folder"]] if snap.get("folder") else \
        sorted(d.name for d in (root / "user").iterdir() if d.is_dir() and d.name != "default") + ["default"]
    last = None
    for folder in folders:
        write_bundle(root, folder, presets)
        try:
            orca.host.preset.bundles.reload_local(BUNDLE)
            break
        except Exception as exc:  # not the signed-in account's folder: try the next
            last = exc
    else:
        raise RuntimeError(f"OrcaSlicer did not take the presets: {last}")

    done, failed = [], []
    for n, s, _parent in plan:
        try:
            orca.host.preset.filament.begin_update(n, PREFIX + preset_name(s)).commit()
            done.append(f"{n}: {spool_label(s)}")
        except Exception as exc:
            failed.append(f"slot {n} ({exc})")
    text = f"{printer['name']}: loaded {len(done)} slot(s)" + (" - " + "; ".join(done) if done else "")
    if failed:
        text += ". Failed: " + "; ".join(failed)
    if notes:
        text += ". Notes: " + "; ".join(notes)
    return text + ". A slot's color follows its preset once you re-pick it in the dropdown if it didn't change."


def run_file_names() -> str:
    root = orca_root()
    if not root:
        raise RuntimeError("Could not find OrcaSlicer's data folder")
    folder = (_snap or take_snapshot() or {}).get("folder")
    folders = [root / "user" / folder] if folder else [d for d in sorted((root / "user").iterdir()) if d.is_dir()]
    changed, right, others, fixed = [], 0, 0, []
    for user in folders:
        fixed += fix_conflicts(user)
        c, r, o = fix_file_names(user)
        changed, right, others = changed + c, right + r, others + o
    repaired = f"Repaired the cloud sync of {len(fixed)} preset(s): {', '.join(fixed)}. " if fixed else ""
    if not changed and not right and not fixed:
        return f"No process preset of yours has {TYPE_IN_NAME} in its Filename format, so nothing was changed."
    counts = (f" Already done: {right}." if right else "") + (f" Left alone, no filament type in the name: {others}." if others else "")
    if not changed and not fixed:
        return "Nothing to change." + counts
    if not changed:
        return repaired + "Now restart OrcaSlicer, before saving any preset or pressing Pull."
    return (f"{repaired}Changed {len(changed)} process preset(s): {', '.join(changed)}.{counts} Now restart OrcaSlicer, before saving any preset or pressing Pull. "
            "The old files are in the spoolswitch_backups folder next to your presets.")


_auto = {"lock": threading.Lock(), "last": 0.0, "printer": None}
AUTO_DELAY = 2.0     # seconds: lets OrcaSlicer finish building the plate before slots are assigned
AUTO_MIN_GAP = 5.0   # seconds between automatic runs


def should_auto(event_name: str, msg: str, printer: str, last_printer: str | None) -> bool:
    """Whether a lifecycle event should start an automatic load."""
    if event_name in ("NewProject", "ProjectOpened"):
        return True
    return event_name == "PresetSelected" and msg == "printer" and printer != last_printer


def _auto_run(cfg: dict) -> None:
    if not _auto["lock"].acquire(blocking=False):
        return
    try:
        time.sleep(AUTO_DELAY)
        run(cfg)
    except Exception:
        pass  # silent: the manual Run action shows errors
    finally:
        _auto["last"] = time.monotonic()
        _auto["lock"].release()


if orca is not None:
    _EVENTS = ("PresetSelected", "PresetSaved", "ProjectOpened", "NewProject")

    class LoadSlots(orca.script.ScriptPluginCapabilityBase):
        """Plugins > Run: put the spools in the printer's slots into the plate's filament slots."""

        def get_name(self):
            return "SpoolSwitch Slots: Load printer slots"

        def get_default_config(self):
            return dict(DEFAULT_CONFIG)

        def _cfg(self) -> dict:
            try:
                return parse_config(self.get_config())
            except Exception:
                return parse_config("")

        def on_lifecycle_event(self, event, ctx):
            # Arrives on the UI thread, where presets may be read; execute() runs on a worker thread.
            events = getattr(orca, "LifecycleEvent", None)
            name = next((n for n in _EVENTS if event == getattr(events, n, None)), None)
            if not name:
                return
            snap = take_snapshot()
            cfg = self._cfg()
            if not (cfg["auto_run"] and snap):
                return
            printer = snap.get("printer")
            fire = should_auto(name, str(getattr(ctx, "msg", "") or ""), printer, _auto["printer"])
            if name == "PresetSelected" and getattr(ctx, "msg", "") == "printer":
                _auto["printer"] = printer
            if fire and time.monotonic() - _auto["last"] > AUTO_MIN_GAP and not _auto["lock"].locked():
                threading.Thread(target=_auto_run, args=(cfg,), daemon=True).start()

        def execute(self):
            try:
                return orca.ExecutionResult.success(run(self._cfg()))
            except Exception as exc:
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, str(exc))

    class KeepPctg(orca.script.ScriptPluginCapabilityBase):
        """Plugins > Run, once per computer: let file names say PCTG."""

        def get_name(self):
            return "SpoolSwitch Slots: Keep PCTG in file names"

        def execute(self):
            try:
                return orca.ExecutionResult.success(run_file_names())
            except Exception as exc:
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, str(exc))

    @orca.plugin
    class SpoolSwitchSlots(orca.base):
        def register_capabilities(self):
            request = getattr(orca, "request_permissions", None)
            root = orca_root()
            if request and root:
                try:
                    # The SpoolSwitch address is a setting, so OrcaSlicer asks about it on first use.
                    request(fs_readwrite=[str(root / "user")], threading=True)
                except Exception:
                    pass  # OrcaSlicer then asks on first use
            orca.register_capability(LoadSlots)
            orca.register_capability(KeepPctg)
