"""QIDI Box RFID tags: what a spool's tag should hold, as a hex line or an MIFARE Classic Tool dump.

A QIDI Box tag is a MIFARE Classic 1K and only block 4 (sector 1, block 0) counts. It comes in two formats, told apart by
byte 2. The exact one has byte 0 the letter and byte 1 the number of a filament ID (QFG00: 47 00), byte 2 10 + the number of
colors, then each color as RGB. It was seen working on a Plus 5 and a Q2 on 2026-12-28.

The old one, which QIDI's own spools have: byte 0 is the material number, byte 1 the color number (one of 24),
byte 2 the maker, the rest zero. The printer (Q2, Plus 5) looks the first two up in tables built
into its firmware, not in its officiall_filas_list.cfg, and calls every tagged spool QIDI. So only the numbers below
work: a material above 50 is refused, and one the firmware has no entry for is taken for PLA. The material also decides
how the box dries a filament. Writing the tag itself is done by an app on the phone; Chrome's Web NFC can't talk to MIFARE Classic.
"""
from __future__ import annotations

import math
import re

from . import spool_labels
from .spoolman import extra_value, spool_colors

COLOR_KEY = "tag_color"                     # Spoolman spool extra field: which color of a multicolor spool goes on its tag
EXTRA_KEY = "qidi_tag"                      # Spoolman spool extra field: the bytes written, as hex without the zeros after them
COLOR_NEAR = 5.0                            # delta E below which two colors look the same on the printer's screen
COLOR_FAR = 20.0                            # delta E above which the palette color is a poor stand-in
GRAY = 12.0                                 # chroma below which a color counts as black, white or gray
TRAILER = "FFFFFFFFFFFFFF078069FFFFFFFFFFFF"   # factory sector trailer: both keys FF.., standard access bits


# ---- the printer's own tables ------------------------------------------------------------
# Read from the Q2 and Plus 5 firmware by github.com/thelegendtubaguy/Valve-Oil (material-metadata.md). Left out because the
# printer takes them for PLA: 10 PLA support, 23 PC, 35 TPEE, 47 PVA, 48 TPU-Aero 64D.
MATERIALS = {
    1: "PLA Rapido", 2: "PLA Matte", 3: "PLA Metal", 4: "PLA Silk", 5: "PLA-CF", 6: "PLA-Wood", 7: "PLA Basic", 8: "PLA Matte Basic",
    11: "ABS Rapido", 12: "ABS-GF", 13: "ABS-Metal", 14: "ABS-Odorless", 15: "TPU-GF", 18: "ASA", 19: "ASA-Aero", 20: "ASA-CF",
    24: "UltraPA", 25: "PA6-CF", 26: "UltraPA-CF25", 27: "PA12-CF", 30: "PAHT-CF", 31: "PAHT-GF", 32: "Support For PAHT",
    33: "Support For PET/PA", 34: "PC/ABS-FR", 36: "PEBA", 37: "PET-CF", 38: "PET-GF", 39: "PETG Basic", 40: "PETG-Tough",
    41: "PETG Rapido", 42: "PETG-CF", 43: "PETG-GF", 44: "PPS-CF", 45: "PETG Translucent", 46: "PPS-GF", 49: "TPU-Aero", 50: "TPU 95A-HF"}
# The ID the firmware itself turns each number into, so both formats give the same slot label, temperatures and drying.
# Each is in the filament lists of both the Q2 and the Plus 5.
CODES = {
    1: "A02", 2: "A01", 3: "A04", 4: "A05", 5: "A50", 6: "A16", 7: "A00", 8: "A03", 11: "B54", 12: "B50", 13: "B55", 14: "B53", 15: "U02",
    18: "B01", 19: "B02", 20: "B51", 24: "N20", 25: "N05", 26: "N21", 27: "N12", 30: "N04", 31: "N14", 32: "S03", 33: "S01", 34: "C02",
    36: "U03", 37: "T01", 38: "T02", 39: "G00", 40: "G03", 41: "G02", 42: "G50", 43: "G51", 44: "P01", 45: "G04", 46: "P02", 49: "U00", 50: "U01"}
CODES = {n: f"{ord(c[0]):02X}{int(c[1:]):02X}" for n, c in CODES.items()}     # as on the tag: "G00" is 4700
COLORS = {
    1: "FAFAFA", 2: "060606", 3: "D9E3ED", 4: "5CF30F", 5: "63E492", 6: "2850FF", 7: "FE98FE", 8: "DFD628",
    9: "228332", 10: "99DEFF", 11: "1714B0", 12: "CEC0FE", 13: "CADE4B", 14: "1353AB", 15: "5EA9FD", 16: "A878FF",
    17: "FE717A", 18: "FF362D", 19: "E2DFCD", 20: "898F9B", 21: "6E3812", 22: "CAC59F", 23: "F28636", 24: "B87F2B"}
BLACK, DARK = 2, (9, 11, 14, 21)             # green, two blues, brown: what stands in for dark colors
VENDORS = {0: "Generic", 1: "QIDI"}
NUMBER = {name: n for n, name in MATERIALS.items()}


def exact_parts(written: str) -> tuple[str, list[str]] | None:
    """(material code, colors) of a tag in the exact format; None if it isn't one."""
    w = (written or "").upper()
    if not re.fullmatch(r"(?:[0-9A-F]{6}){2,5}", w):
        return None
    letter, number, count = bytes.fromhex(w[:6])
    if not (0x41 <= letter <= 0x5A and number <= 99 and count == 0x10 + len(w) // 6 - 1):
        return None
    return w[:4], [w[i:i + 6] for i in range(6, len(w), 6)]


def readable(written: str) -> bool:
    """Whether the printer understands what was written, in either format."""
    if len(written) != 6:
        return exact_parts(written) is not None
    m, c, v = bytes.fromhex(written)
    return m in MATERIALS and c in COLORS and v < 16


# ---- color: nearest of the printer's palette ---------------------------------------------
def _lab(rgb: str) -> tuple[float, float, float]:
    c = [int(rgb[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    c = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
    x = (0.4124564 * c[0] + 0.3575761 * c[1] + 0.1804375 * c[2]) / 0.95047
    y = 0.2126729 * c[0] + 0.7151522 * c[1] + 0.0721750 * c[2]
    z = (0.0193339 * c[0] + 0.1191920 * c[1] + 0.9503041 * c[2]) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 216 / 24389 else (24389 / 27 * t + 16) / 116
    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def _hue(rgb: str) -> float:
    _, a, b = _lab(rgb)
    return math.degrees(math.atan2(b, a))


def delta_e(a: str, b: str) -> float:
    """CIEDE2000 between two RRGGBB colors."""
    l1, a1, b1 = _lab(a)
    l2, a2, b2 = _lab(b)
    c1, c2 = math.hypot(a1, b1), math.hypot(a2, b2)
    g = 0.5 * (1 - math.sqrt(((c1 + c2) / 2) ** 7 / (((c1 + c2) / 2) ** 7 + 25 ** 7)))
    a1p, a2p = a1 * (1 + g), a2 * (1 + g)
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360 if c1p else 0.0
    h2p = math.degrees(math.atan2(b2, a2p)) % 360 if c2p else 0.0
    dl, dc = l2 - l1, c2p - c1p
    if not c1p * c2p:
        dh = 0.0
    else:
        dh = h2p - h1p
        dh += -360 if dh > 180 else 360 if dh < -180 else 0
    dhh = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dh / 2))
    lm, cm = (l1 + l2) / 2, (c1p + c2p) / 2
    if not c1p * c2p:
        hm = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hm = (h1p + h2p) / 2
    else:
        hm = (h1p + h2p + (360 if h1p + h2p < 360 else -360)) / 2
    t = (1 - 0.17 * math.cos(math.radians(hm - 30)) + 0.24 * math.cos(math.radians(2 * hm))
         + 0.32 * math.cos(math.radians(3 * hm + 6)) - 0.20 * math.cos(math.radians(4 * hm - 63)))
    sl = 1 + 0.015 * (lm - 50) ** 2 / math.sqrt(20 + (lm - 50) ** 2)
    sc, sh = 1 + 0.045 * cm, 1 + 0.015 * cm * t
    rt = (-2 * math.sqrt(cm ** 7 / (cm ** 7 + 25 ** 7))
          * math.sin(math.radians(60 * math.exp(-(((hm - 275) / 25) ** 2)))))
    return math.sqrt((dl / sl) ** 2 + (dc / sc) ** 2 + (dhh / sh) ** 2 + rt * (dc / sc) * (dhh / sh))


def nearest_color(rgb: str, palette: dict[int, str] = COLORS) -> tuple[int, float]:
    """(color number, delta E) of the palette color closest to rgb. The palette has no dark green or navy, so a dark color
    can be closest to black: one that isn't a gray gets the DARK color of the nearest hue instead."""
    best = min(palette, key=lambda n: delta_e(rgb, palette[n]))
    if best == BLACK and palette is COLORS and math.hypot(*_lab(rgb)[1:]) > GRAY:
        turn = lambda n: abs((_hue(rgb) - _hue(palette[n]) + 180) % 360 - 180)
        best = min(DARK, key=turn)
    return best, delta_e(rgb, palette[best])


def tag_color(spool: dict) -> str:
    """The one color (RRGGBB) a spool's tag gets, "" if it has none. Of several: the one chosen before, else the one
    already on its QIDI tag, else the first that isn't black, white or gray, as those are the least telling."""
    colors = [c.lstrip("#")[:6] for c in spool_colors(spool)]
    if len(colors) < 2:
        return colors[0] if colors else ""
    chosen = (extra_value(spool, COLOR_KEY) or "").upper()
    if chosen in colors:
        return chosen
    written = extra_value(spool, EXTRA_KEY) or ""
    if re.fullmatch(r"[0-9A-Fa-f]{6}", written):
        on_tag = next((c for c in colors if nearest_color(c)[0] == int(written[2:4], 16)), None)
        if on_tag:
            return on_tag
    exact = exact_parts(written)
    if exact and exact[1][0] in colors:
        return exact[1][0]
    return next((c for c in colors if math.hypot(*_lab(c)[1:]) > GRAY), colors[0])


# ---- material: Spoolman's material + name -> the closest one the printer knows -------------
# First match wins. Each rule: (base material pattern, words in the spool's text, name in MATERIALS, what to warn about).
_RULES: list[tuple[str, str, str, str]] = [
    (r"^PLA", r"\bcf\b|carbon(?! ?black)", "PLA-CF", ""),
    (r"^PLA", r"\bwood", "PLA-Wood", ""),
    (r"^PLA", r"matte", "PLA Matte", ""),
    (r"^PLA", r"silk", "PLA Silk", ""),
    (r"^PLA", r"\bmetal", "PLA Metal", ""),
    (r"^PLA", r"galaxy|sparkle|glitter|twinkl", "PLA Basic", ""),
    (r"^PLA", r"rapido|high.?speed|hyper|\bhs\b", "PLA Rapido", ""),
    (r"^PLA", r"", "PLA Basic", ""),
    (r"^PET-?G", r"\bcf\b|carbon(?! ?black)", "PETG-CF", ""),
    (r"^PET-?G", r"\bgf\b|glass", "PETG-GF", ""),
    (r"^PET-?G", r"tough", "PETG-Tough", ""),
    (r"^PET-?G", r"rapido|high.?speed|hyper|\bhs\b", "PETG Rapido", ""),
    (r"^PET-?G", r"translucent|transparent|clear", "PETG Translucent", ""),
    (r"^PET-?G", r"", "PETG Basic", ""),
    (r"PCTG", r"\bcf\b|carbon(?! ?black)", "PETG-CF", "the printer has no PCTG: it treats this spool as PETG-CF"),
    (r"PCTG", r"\bgf\b|glass", "PETG-GF", "the printer has no PCTG: it treats this spool as PETG-GF"),
    (r"PCTG", r"", "PETG Basic", "the printer has no PCTG: it treats this spool as PETG"),
    (r"^PET", r"\bcf\b|carbon(?! ?black)", "PET-CF", ""),
    (r"^PET", r"\bgf\b|glass", "PET-GF", ""),
    (r"^ABS", r"\bgf\b|glass", "ABS-GF", ""),
    (r"^ABS", r"\bmetal", "ABS-Metal", ""),
    (r"^ABS", r"", "ABS Rapido", ""),
    (r"^ASA", r"\bcf\b|carbon(?! ?black)", "ASA-CF", ""),
    (r"^ASA", r"aero", "ASA-Aero", ""),
    (r"^ASA", r"", "ASA", ""),
    (r"^TPU", r"aero", "TPU-Aero", ""),
    (r"^TPU", r"\bgf\b|glass", "TPU-GF", ""),
    (r"^TPU", r"", "TPU 95A-HF", ""),
    (r"^PC$", r"", "PC/ABS-FR", "a tag can't say PC: closest is PC/ABS-FR, which dries the same. Generic PC can be picked on the printer's screen"),
    (r"^PVA$", r"", "PLA Basic", "the printer has no PVA: closest is PLA Basic, for its low drying temperature. The slot will say PLA"),
    (r"^PA|NYLON", r"\bcf\b|carbon(?! ?black)", "PA6-CF", ""),
    (r"^PA|NYLON", r"\bgf\b|glass", "PAHT-GF", "closest is PAHT-GF, which may run hotter than this nylon: check the temperature on the printer"),
    (r"^PA|NYLON", r"", "UltraPA", "closest is UltraPA, which runs at 250 to 300 °C: check the temperature on the printer"),
]


def pick_material(material: str, text: str) -> tuple[int | None, str, str]:
    """(material number, why, warning) for a Spoolman material ("PLA") and the words around it (type + color name)."""
    base = (material or "").strip().upper().replace(" ", "")
    hay = f"{material} {text}".lower()
    for pat, words, name, warning in _RULES:
        if re.search(pat, base) and re.search(words, hay):
            return NUMBER[name], f"{material or '?'} → {name}", warning
    return None, f"the printer knows no tag for {material or 'this material'}: set the slot on its screen", ""


# ---- one spool's tag ----------------------------------------------------------------------
def tag_hex(material: int, color: int, vendor: int) -> str:
    for what, v in (("material", material), ("color", color), ("vendor", vendor)):
        if not 0 <= v <= 255:
            raise ValueError(f"{what} number {v} doesn't fit in a byte")
    return f"{material:02X}{color:02X}{vendor:02X}" + "00" * 13


def exact_hex(material: int, rgb: str) -> str:
    return f"{CODES[material]}11{rgb.upper()}" + "00" * 10


def mct_dump(written: str) -> str:
    """An MIFARE Classic Tool dump (.mct) of a blank 1K tag with block 4 set. Block 0 is left zero: MCT doesn't
    write it, and it holds the tag's own UID. The trailers are the factory ones, so use it on tags that still have them."""
    lines = []
    for sector in range(16):
        lines.append(f"+Sector: {sector}")
        blocks = ["00" * 16] * 3
        if sector == 1:
            blocks[0] = written.upper().ljust(32, "0")
        lines += blocks + [TRAILER]
    return "\n".join(lines) + "\n"


def suggest(spool: dict, tdfp_color: str = "") -> dict:
    """What a spool's tag should hold, and why, or what is missing."""
    f = spool.get("filament") or {}
    lb = spool_labels.from_spool(spool, tdfp_color)
    notes: list[str] = []
    old_notes: list[str] = []                   # only about the old format

    mat, why, warning = pick_material(f.get("material") or "", f"{lb['material']} {f.get('name') or ''}")
    if mat is None or warning:
        notes.append(warning or why)

    colors = spool_colors(spool)
    col, de, rgb = None, None, ""
    if colors:
        rgb = tag_color(spool)
        col, de = nearest_color(rgb)
        if len(colors) > 1:
            notes.append(f"several colors: #{rgb} is used")
        if de > COLOR_FAR:
            old_notes.append(f"nearest palette color is far off (ΔE {de:.0f})")
    else:
        notes.append("no color in Spoolman")

    brand = (f.get("vendor") or {}).get("name") or ""
    ven = 1 if brand.lower().startswith("qidi") else 0          # the printer calls both QIDI

    best = exact = None
    if None not in (mat, col):
        best, exact = tag_hex(mat, col, ven), exact_hex(mat, rgb)
    return {"material": mat, "material_why": why, "color": col, "color_rgb": rgb,
            "choices": {c: nearest_color(c)[0] for c in dict.fromkeys(x.lstrip("#")[:6] for x in colors)}, "delta_e": None if de is None else round(de, 1),
            "vendor": ven, "brand": brand, "hex": best, "exact": exact, "notes": notes, "old_notes": old_notes}


def state(written: str, tag: dict) -> str:
    """How a tag that was written compares: "" nothing written, "unreadable" to the printer, "other" material or color,
    "close" when it is right but its old format shows a color that can be told from the spool's, "ok"."""
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{6}){1,5}", written or ""):
        return ""
    if not readable(written):
        return "unreadable"
    if not tag["hex"]:
        return "other"
    exact = exact_parts(written)
    if exact:
        return "ok" if exact[0] == CODES[tag["material"]] and delta_e(exact[1][0], tag["color_rgb"]) < COLOR_NEAR else "other"
    if tag["hex"][:4] != written[:4].upper():
        return "other"
    return "ok" if tag["delta_e"] < COLOR_NEAR else "close"
