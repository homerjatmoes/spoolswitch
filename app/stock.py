"""Which of OrcaSlicer's own filament profiles fits a spool, and the settings Spoolman puts on top of it.

A brand's own profile comes first (orca_catalog.json lists what OrcaSlicer ships), then the stand-ins of
orca_rules.yaml, which differ per kind of printer. A profile name saved on the filament in Spoolman wins over both.
The OrcaSlicer plugin builds each spool's preset on the profile named here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from functools import lru_cache
from pathlib import Path

import httpx
import yaml

from . import qidi_tags
from .spoolman import Spoolman, error_text, extra_value, spool_label

log = logging.getLogger("spoolswitch.stock")
HERE = Path(__file__).parent
KINDS = ("qidi", "creality")
PROFILE_FIELDS = {"qidi": ("orca_profile_qidi", "Orca profile (QIDI)"), "creality": ("orca_profile_i7", "Orca profile (i7)")}
# Spoolman filament field -> (name there, type, the OrcaSlicer settings it fills)
SETTING_FIELDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "orca_nozzle_first": ("Nozzle, first layer", "integer", ("nozzle_temperature_initial_layer",)),
    "orca_nozzle": ("Nozzle, other layers", "integer", ("nozzle_temperature",)),
    "orca_bed_supertack": ("Bed, SuperTack", "integer", ("supertack_plate_temp", "supertack_plate_temp_initial_layer")),
    "orca_bed_cool": ("Bed, Cool plate", "integer", ("cool_plate_temp", "cool_plate_temp_initial_layer")),
    "orca_bed_textured_cool": ("Bed, Textured Cool plate", "integer",
                               ("textured_cool_plate_temp", "textured_cool_plate_temp_initial_layer")),
    "orca_bed_engineering": ("Bed, Engineering plate", "integer", ("eng_plate_temp", "eng_plate_temp_initial_layer")),
    "orca_bed_smooth": ("Bed, Smooth PEI", "integer", ("hot_plate_temp", "hot_plate_temp_initial_layer")),
    "orca_bed_textured": ("Bed, Textured PEI", "integer", ("textured_plate_temp", "textured_plate_temp_initial_layer")),
    "orca_chamber": ("Chamber target", "integer", ("chamber_temperature",)),
    "orca_chamber_min": ("Chamber minimum", "integer", ("chamber_minimal_temperature",)),
    "orca_chamber_on": ("Chamber control on", "boolean", ("activate_chamber_temp_control",)),
    "orca_fan_min": ("Fan, slowest", "integer", ("fan_min_speed",)),
    "orca_fan_max": ("Fan, fastest", "integer", ("fan_max_speed",)),
    "orca_fan_overhang": ("Fan, overhangs", "integer", ("overhang_fan_speed",)),
    "orca_fan_side": ("Side fan", "integer", ("additional_cooling_fan_speed",)),
    "orca_flow": ("Max flow", "float", ("filament_max_volumetric_speed",)),
    "orca_ratio": ("Flow ratio", "float", ("filament_flow_ratio",)),
    "orca_pa": ("Pressure advance", "float", ("pressure_advance",)),
    "orca_nozzle_max": ("Nozzle, highest (purging)", "integer", ("nozzle_temperature_range_high",)),
}
LIMITS = {"nozzle": 400, "bed": 150, "chamber": 100, "fan": 100, "flow": 60, "ratio": 2, "pa": 2}
LOWEST = {"orca_flow": 0.5, "orca_ratio": 0.5, "orca_nozzle_max": 150}      # OrcaSlicer can't slice with no flow at all
# Fans with a speed of their own, which would still run with "Fan, fastest" at 0.
OTHER_FANS = ("overhang_fan_speed", "internal_bridge_fan_speed", "support_material_interface_fan_speed", "ironing_fan_speed",
              "additional_cooling_fan_speed")


def unit(field: str) -> str | None:
    if SETTING_FIELDS[field][1] == "boolean":
        return None
    if field in ("orca_ratio", "orca_pa"):
        return None
    return "%" if field.startswith("orca_fan") else "mm³/s" if field == "orca_flow" else "°C"

# ---- reading a material and its type out of text -----------------------------------------------
_BASES = [("PC-ABS", r"pc[-/ ]?abs"), ("PCTG", r"pctg"), ("PETG", r"r?pet-?g"), ("PET", r"pet"), ("PLA", r"[re]?pla"), ("ABS", r"r?abs"),
          ("ASA", r"asa"), ("TPU", r"tp[ue]"), ("PVA", r"pva"), ("HIPS", r"hips"), ("PPS", r"pps"), ("PPA", r"ppa"),
          ("PP", r"pp"), ("PEBA", r"peba"), ("PA", r"(?:ultra)?pa(?:ht|\d+)?|nylon"), ("PC", r"pc")]
_FIBERS = [("CF", r"r?cf\d*|carbon(?! ?black)"), ("GF", r"gf\d*|glass")]
_SAME = [(r"metallic", "metal"), (r"glitter|twinkl\w*|stardust", "sparkle"), (r"transparent|clear", "translucent"),
         (r"fluo\w*", "neon"), (r"high[- ]?(?:speed|flow)|rapido?|hyper|hs|hf", "fast"), (r"plus", "+"),
         (r"foam\w*|lw|light[- ]?weight", "aero"), (r"luminous|glow[- ]in[- ]the[- ]dark", "luminous")]
_LINES = {"polylite": 0.4, "panchroma": 0.5, "polyterra": 0.6, "fiberon": 0.4, "cr": 0.1, "ender": 0.4, "en": 0.5, "hp": 0.5}
_PLAIN = {"basic", "standard", "filament", "3d", "fuel"}
_FINISH = {"matte", "silk", "marble", "galaxy", "sparkle", "metal", "glow", "luminous", "translucent", "wood", "satin",
           "celestial", "starlight", "neon", "tough", "aero", "fast", "+", "pro", "dual"}


def _word(rx: str) -> str:
    return rf"(?<![a-z0-9])(?:{rx})(?![a-z0-9])"


def material_of(text: str) -> tuple[str, str]:
    """("PLA", "PLA-CF"): the base material and the key the rules use for it. Unknown text gives itself."""
    low = text.lower()
    base = next((b for b, rx in _BASES if re.search(_word(rx), low)), text.strip().upper())
    fiber = next((f for f, rx in _FIBERS if re.search(_word(rx), low)), "")
    return base, f"{base}-{fiber}" if fiber else base


def words_of(text: str) -> set[str]:
    low = text.lower()
    for rx, same in _SAME:
        low = re.sub(_word(rx), f" {same} ", low)
    return set(re.findall(r"\+|[a-z0-9]+", low))


def norm_brand(name: str) -> str:
    n = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return {"bambu": "bambulab", "qiditech": "qidi", "marsworks": "marswork", "soleeyin": "soleyin", "3dfuel": "3dfuel",
            "crealityender": "creality", "ender": "creality"}.get(n, n)


# ---- catalog and rules -------------------------------------------------------------------------
@lru_cache(maxsize=1)
def catalog() -> dict[str, dict]:
    return json.loads((HERE / "orca_catalog.json").read_text(encoding="utf-8"))["profiles"]


@lru_cache(maxsize=1)
def _by_brand() -> dict[str, list[tuple[str, str, set[str]]]]:
    """brand -> [(profile, material key, the words that set it apart)]"""
    out: dict[str, list] = {}
    for name, p in catalog().items():
        if "support" in name.lower():
            continue
        brand = "soleyin" if name.startswith("Soleyin") else norm_brand(p["vendor"])
        _, key = material_of(f"{p['type']} {name}")
        words = {w for w in words_of(name) if material_of(w)[1] == w.upper() and not re.fullmatch(r"r?[cg]f\d*", w)
                 and not re.fullmatch("|".join(rx for _, rx in _BASES), w)}
        out.setdefault(brand, []).append((name, key, words - words_of(p["vendor"]) - _PLAIN - {brand, "bambu"}))
    return out


def _merge(base: dict, over: dict) -> dict:
    return {**base, **{k: _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
                       for k, v in over.items()}}


def load_rules(data_dir: Path | None = None) -> dict:
    rules = yaml.safe_load((HERE / "orca_rules.yaml").read_text(encoding="utf-8"))
    own = data_dir / "orca_rules.yaml" if data_dir else None
    if own and own.exists():
        try:
            extra = yaml.safe_load(own.read_text(encoding="utf-8")) or {}
            if not isinstance(extra, dict):
                raise ValueError("it should start with unknown:, brands: or chamber:")
            rules = _merge(rules, extra)
        except (yaml.YAMLError, ValueError) as exc:
            log.error("%s was ignored: %s", own, exc)
    return rules


def available(name: str, kind: str) -> bool:
    p = catalog().get(name)
    return bool(p) and (kind in p or "any" in p)


# ---- the match -----------------------------------------------------------------------------------
def _own_profile(brand: str, key: str, words: set[str], kind: str) -> str | None:
    best = None
    for name, material, special in _by_brand().get(brand, []):
        if material != key or not available(name, kind):
            continue
        hit = special & words
        score = sum(4 if w in _FINISH else 3 for w in hit) - sum(_LINES.get(w, 2) for w in special - words)
        rank = (score, kind in catalog()[name], -len(name))
        if best is None or rank > best[0]:
            best = (rank, name)
    return best[1] if best else None


def _stand_in(table: dict | None, key: str, words: set[str], kind: str, finish: bool) -> str | None:
    entry = (table or {}).get(key) or {}
    if isinstance(entry, (str, list)):
        entry = {"any": entry}
    names = [v for k, v in entry.items() if k != "any" and k.lower() in words] if finish else [entry.get("any")]
    for value in names:
        for name in value if isinstance(value, list) else [value]:
            if name and available(name, kind):
                return name
    return None


def match(spool: dict, kind: str, rules: dict) -> tuple[str | None, str]:
    """(profile, where it came from: saved, brand, stand-in or none) for a spool on one kind of printer."""
    f = spool.get("filament") or {}
    saved = (extra_value(f, PROFILE_FIELDS[kind][0]) or "").strip()
    if saved:
        return saved, "saved"
    text = f"{f.get('material') or ''} {f.get('name') or ''}"
    base, key = material_of(f.get("material") or "")
    if key == base:                                    # "PLA" with "Carbon Fiber" in the name
        fiber = material_of(text)[1]
        key = fiber if fiber.startswith(base + "-") else key
    words = words_of(text)
    brand = norm_brand((f.get("vendor") or {}).get("name") or "")
    unknown = (rules.get("unknown") or {}).get(kind) or {}
    special = next((v for k, v in (rules.get("brands") or {}).items() if norm_brand(k) == brand), None)
    if special and special.get(kind):
        for table, finish in ((special[kind], True), (unknown, True) if key in special[kind] else ({}, True), (special[kind], False)):
            name = _stand_in(table, key, words, kind, finish)
            if name:
                return name, "stand-in"
    elif brand != "soleyin":
        name = _own_profile(brand, key, words, kind)
        if name:
            return name, "brand"
    name = _stand_in(unknown, key, words, kind, True) or _stand_in(unknown, key, words, kind, False) \
        or next((n for n in (f"Generic {key}", f"Generic {base}") if available(n, kind)), None)
    return name, "stand-in" if name else "none"


def values(name: str | None, kind: str) -> dict:
    p = catalog().get(name or "") or {}
    return p.get(kind) or p.get("any") or {}


def overrides(filament: dict) -> dict[str, int | float | bool]:
    """The optional settings filled in on the filament in Spoolman, by field."""
    out: dict[str, int | float | bool] = {}
    for field, (_, ftype, _) in SETTING_FIELDS.items():
        raw = extra_value(filament, field)
        if raw is None:
            continue
        if ftype == "boolean":
            out[field] = raw.lower() == "true"
        else:
            try:
                out[field] = float(raw) if ftype == "float" else round(float(raw))
            except ValueError:
                continue
    return out


def orca_settings(spool: dict, kind: str, profile: str | None, rules: dict) -> dict[str, int | float]:
    """OrcaSlicer settings to put on top of the profile: Spoolman's own values, and a chamber temperature where
    the material needs one and the profile has none."""
    f = spool.get("filament") or {}
    out: dict[str, int | float] = {}
    if kind == "qidi" and not values(profile, kind).get("chamber"):
        text = f"{f.get('material') or ''} {f.get('name') or ''}"
        base, key = material_of(f.get("material") or "")
        full = material_of(text)[1]
        temp = (rules.get("chamber") or {}).get(full if full.startswith(base) else key)
        if temp:
            out["chamber_temperature"] = int(temp)
    for value, keys in ((f.get("settings_extruder_temp"), ("orca_nozzle_first", "orca_nozzle")),
                        (f.get("settings_bed_temp"), ("orca_bed_smooth", "orca_bed_textured"))):
        for field in keys if value else ():
            out.update({k: round(float(value)) for k in SETTING_FIELDS[field][2]})
    for field, value in overrides(f).items():
        out.update({k: value if isinstance(value, float) else int(value) for k in SETTING_FIELDS[field][2]})
    if "pressure_advance" in out:
        out["enable_pressure_advance"] = 1
    low, high, stock = out.get("fan_min_speed"), out.get("fan_max_speed"), values(profile, kind)
    if high is not None:                               # the slowest can't be above the fastest, which wins
        out["fan_min_speed"] = min(stock.get("fan_min", 0) if low is None else low, high)
        if high == 0:
            out.update({k: 0 for k in OTHER_FANS if k not in out})
    elif low is not None:
        out["fan_max_speed"] = max(stock.get("fan_max", 100), low)
    return out


def print_type(spool: dict, kind: str) -> str | None:
    """The filament type a sliced file has to name when it isn't the spool's own. A QIDI only prints from a slot whose
    type equals the file's; it has no PCTG, so those slots say what the tag says: PETG, PETG-CF or PETG-GF."""
    f = spool.get("filament") or {}
    if kind != "qidi" or material_of(f.get("material") or "")[0] != "PCTG":
        return None
    number = qidi_tags.pick_material(f["material"], f.get("name") or "")[0]
    return qidi_tags.MATERIALS[number].split()[0]


def shown(spool: dict, kind: str, profile: str | None, rules: dict) -> dict:
    """The main values that result, for the page."""
    v, o = values(profile, kind), orca_settings(spool, kind, profile, rules)
    get = lambda key, short: o.get(key, v.get(short))
    return {"first": get("nozzle_temperature_initial_layer", "first"), "nozzle": get("nozzle_temperature", "nozzle"),
            "smooth": get("hot_plate_temp", "smooth"), "textured": get("textured_plate_temp", "textured"),
            "chamber": get("chamber_temperature", "chamber") if kind == "qidi" else None,
            "fan_min": get("fan_min_speed", "fan_min"), "fan_max": get("fan_max_speed", "fan_max"),
            "flow": get("filament_max_volumetric_speed", "flow")}


# ---- the page: review, then save to Spoolman --------------------------------------------------------
class Stock:
    def __init__(self, spoolman: Spoolman, data_dir: Path) -> None:
        self.spoolman, self.data_dir = spoolman, data_dir
        self.rules = load_rules(data_dir)
        self._saving = asyncio.Lock()

    def for_slot(self, spool: dict, kind: str) -> dict:
        """What the OrcaSlicer plugin needs for one spool in one printer."""
        name, how = match(spool, kind, self.rules)
        return {"profile": name, "profile_from": how, "settings": orca_settings(spool, kind, name, self.rules),
                "print_type": print_type(spool, kind)}

    async def rows(self) -> list[dict]:
        found: dict[int, dict] = {}
        for s in await self.spoolman.spools():
            f = s.get("filament") or {}
            if f.get("id") is None:
                continue
            if f["id"] in found:
                found[f["id"]]["spools"].append(s["id"])
                continue
            row = {"id": f["id"], "label": spool_label(s), "spools": [s["id"]], "settings": overrides(f),
                   "color": (f.get("multi_color_hexes") or f.get("color_hex") or "").split(",")[0].lstrip("#")[:6],
                   "old": {"nozzle": f.get("settings_extruder_temp"), "bed": f.get("settings_bed_temp")}}
            for kind in KINDS:
                name, how = match(s, kind, self.rules)
                row[kind] = {"profile": name, "from": how, "known": available(name or "", kind),
                             "temps": shown(s, kind, name, self.rules)}
            found[f["id"]] = row
        return sorted(found.values(), key=lambda r: r["label"].lower())

    async def save(self, items: list[dict]) -> dict:
        """items: {id, profiles: {kind: name or None}, settings: {field: value or None}}. None empties a field."""
        for i in items:
            for kind, name in i["profiles"].items():
                if kind not in KINDS or (name and not available(name, kind)):
                    raise ValueError(f"OrcaSlicer has no profile “{name}” for this printer")
            for field, value in i["settings"].items():
                if field not in SETTING_FIELDS:
                    raise ValueError(f"unknown setting {field}")
                if value is None or SETTING_FIELDS[field][1] == "boolean":
                    continue
                top = next(v for k, v in LIMITS.items() if f"orca_{k}" in field)
                low = LOWEST.get(field, 0)
                if not low <= value <= top:
                    raise ValueError(f"{SETTING_FIELDS[field][0]} should be {low} to {top} {unit(field) or ''}".rstrip())
        async with self._saving:
            before = {s["filament"]["id"]: s["filament"] for s in await self.spoolman.spools()
                      if (s.get("filament") or {}).get("id") is not None}
            items = [i for i in items if i["id"] in before]
            if not items:
                return {"written": 0, "errors": []}
            folder = self.data_dir / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / (time.strftime("filaments-orca-%Y%m%d-%H%M%S") + f"-{time.time_ns() // 1000 % 1000000:06d}.json")
            backup.write_text(json.dumps([before[i["id"]] for i in items], indent=1))
            wanted = [(k, n, "text", None) for k, n in PROFILE_FIELDS.values()] + \
                     [(k, n, t, unit(k)) for k, (n, t, _) in SETTING_FIELDS.items()]
            await self.spoolman.ensure_filament_fields(wanted, order=60)
            written, errors = 0, []
            for i in items:
                extra = {PROFILE_FIELDS[k][0]: json.dumps(v) if v else None for k, v in i["profiles"].items()}
                extra.update({k: None if v is None else json.dumps({"boolean": bool, "float": float}.get(SETTING_FIELDS[k][1], int)(v))
                              for k, v in i["settings"].items()})
                if not extra:
                    continue
                try:
                    await self.spoolman.patch_filament(i["id"], {"extra": extra})
                    written += 1
                except httpx.HTTPError as exc:
                    errors.append(f"filament {i['id']}: {error_text(exc)}")
            log.info("OrcaSlicer profiles saved on %d filaments; backup %s", written, backup)
            return {"written": written, "errors": errors, "backup": backup.name}
