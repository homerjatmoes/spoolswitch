"""Creality CFS tags for the i7s: what a spool's tag should hold.

A tag says the maker (always Creality), a five-digit material code, one color and the filament's length. The layout
and the lock are documented by the community (github.com/DnG-Crafts/K2-RFID); Creality hasn't published them. The Android
app locks and encrypts the text built here.
"""
from __future__ import annotations

from .qidi_tags import tag_color
from .spoolman import spool_colors
from .stock import material_of, words_of

EXTRA_KEY = "creality_tag"       # Spoolman spool field: the material code written
UID_KEY = "tag_uid"              # Spoolman spool field: the tags on this spool, "04A1B2C3:qidi,0A0B0C0D:creality"
PAYLOAD = 96                     # characters: the first 48 are encrypted on the tag, the rest name the printer

MATERIALS = {
    "04001": "CR-PLA", "14001": "CR-PLA Matte", "05001": "CR-Silk", "15001": "CR-PLA Fluo", "17001": "CR-Wood",
    "13001": "CR-PLA Carbon", "01001": "Hyper PLA", "02001": "Hyper PLA-CF", "29001": "Hyper Marble", "01004": "Hyper Stardust",
    "01002": "Hyper L-W PLA", "18001": "HP Ultra PLA", "08001": "Ender-PLA", "09001": "EN-PLA+", "09002": "Ender Fast PLA",
    "01601": "Soleyin Ultra PLA", "06001": "CR-PETG", "06002": "Hyper PETG", "06003": "Hyper PETG-CF", "07001": "CR-ABS",
    "03001": "Hyper ABS", "19001": "HP-ASA", "16001": "CR-TPU", "10001": "HP-TPU", "11001": "CR-Nylon", "07002": "Hyper PC",
    "12003": "Hyper PAHT-CF", "12002": "Hyper PPA-CF", "12004": "Hyper PA612-CF", "12005": "Hyper PA6-CF",
    "00001": "Generic PLA", "00002": "Generic PLA-Silk", "00006": "Generic PLA-CF", "00003": "Generic PETG",
    "00014": "Generic PETG-CF", "00027": "Generic PETG-GF", "00032": "Generic PCTG", "00020": "Generic PET",
    "00013": "Generic PET-CF", "00004": "Generic ABS", "00007": "Generic ASA", "00033": "Generic ASA-CF", "00005": "Generic TPU",
    "00026": "Generic TPU 64D", "00021": "Generic PC", "00008": "Generic PA", "00009": "Generic PA-CF", "00034": "Generic PA6-GF",
    "00015": "Generic PA6-CF", "00025": "Generic PA12-CF", "00016": "Generic PAHT-CF", "00022": "Generic PA612-CF",
    "00017": "Generic PPS", "00018": "Generic PPS-CF", "00019": "Generic PP", "00031": "Generic PP-CF", "00010": "Generic BVOH",
    "00011": "Generic PVA", "00012": "Generic HIPS", "00023": "Generic Support for PA", "00024": "Generic Support for PLA",
}
# material -> type word -> code; "" is any other type
_CODES = {
    "PLA": {"matte": "14001", "silk": "05001", "wood": "17001", "neon": "15001", "marble": "29001", "sparkle": "01004",
            "aero": "01002", "fast": "01001", "": "04001"},
    "PLA-CF": {"": "02001"}, "PETG": {"fast": "06002", "": "06001"}, "PETG-CF": {"": "06003"}, "ABS": {"fast": "03001", "": "07001"},
    "ASA": {"": "19001"}, "TPU": {"": "00005"},
}
_GENERIC = {name.removeprefix("Generic ").upper(): code for code, name in MATERIALS.items() if name.startswith("Generic ")}
_LENGTHS = {1000: "0330", 750: "0247", 600: "0198", 500: "0165", 250: "0082"}    # grams -> meters


def pick_material(spool: dict) -> str | None:
    f = spool.get("filament") or {}
    text = f"{f.get('material') or ''} {f.get('name') or ''}"
    base, key = material_of(f.get("material") or "")
    full = material_of(text)[1]
    key = full if full.startswith(base + "-") else key
    words = words_of(text)
    if key == "TPU" and ((f.get("vendor") or {}).get("name") or "").strip().lower() == "creality":
        return "10001" if "hp" in text.lower() else "16001"
    codes = _CODES.get(key) or {}
    return next((c for w, c in codes.items() if w and w in words), None) or codes.get("") or _GENERIC.get(key) or _GENERIC.get(base)


def payload(spool_id: int, material: str, color: str, grams: float | None) -> str:
    """The 96 characters of a tag. The serial number is the spool's number."""
    nearest = min(_LENGTHS, key=lambda g: abs(g - (grams or 1000)))
    head = "AB124" + "0276" + "A2" + "1" + material + "0" + color.upper() + _LENGTHS[nearest] + f"{spool_id % 1000000:06d}" + "0" * 14
    return (head + "i7").ljust(PAYLOAD)


def suggest(spool: dict, color: str | None = None) -> dict:
    """A tag for this spool in this color (tag_color's if None), or what is missing. `text` has the material code where the page can put another one."""
    f = spool.get("filament") or {}
    colors, code, notes = spool_colors(spool), pick_material(spool), []
    if not colors:
        notes.append("no color in Spoolman")
    if not code:
        notes.append(f"Creality has no code for {f.get('material') or 'this material'}")
    color = tag_color(spool) if color is None else color
    grams = spool.get("initial_weight") or f.get("weight")
    return {"material": code, "color": color, "notes": notes,
            "text": payload(spool["id"], "#####", color, grams) if color else ""}
