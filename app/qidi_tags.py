"""QIDI Box RFID tags: which three bytes a spool's tag should hold, as a hex line or an MIFARE Classic Tool dump.

A QIDI Box tag is a MIFARE Classic 1K. Block 4 (sector 1, block 0) holds 16 bytes: byte 0 is the material number,
byte 1 the color number, byte 2 the vendor number, the rest zero. The numbers are positions in the printer's
officiall_filas_list.cfg ([filaN], [colordict], [vendor_list]), which the user uploads here so the tags always match
the file on the printers. Writing the tag itself is done by an app on the phone (MIFARE Classic Tool); Chrome's Web NFC
can't talk to MIFARE Classic.
"""
from __future__ import annotations

import configparser
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import spool_labels
from .spoolman import extra_value, spool_colors

CFG_NAME = "officiall_filas_list.cfg"
COLOR_KEY = "tag_color"                     # Spoolman spool extra field: which color of a multicolor spool goes on its tag
EXTRA_KEY = "qidi_tag"                      # Spoolman spool extra field: the three bytes written, as hex
STOCK_MAX_MATERIAL = 50                     # QIDI's tag spec: material codes 1-50
COLOR_FAR = 20.0                            # delta E above which the palette color is a poor stand-in
GRAY = 12.0                                 # chroma below which a color counts as black, white or gray
TRAILER = "FFFFFFFFFFFFFF078069FFFFFFFFFFFF"   # factory sector trailer: both keys FF.., standard access bits


# ---- the printer's list ----------------------------------------------------------------
@dataclass
class Table:
    materials: dict[int, str] = field(default_factory=dict)       # number -> name (blank slots left out)
    colors: dict[int, str] = field(default_factory=dict)          # number -> RRGGBB
    vendors: dict[int, str] = field(default_factory=dict)         # number -> name

    def material_by_name(self, name: str) -> int | None:
        want = name.strip().casefold()
        return next((n for n, m in self.materials.items() if m.casefold() == want), None)


def parse_cfg(text: str) -> Table:
    """Read officiall_filas_list.cfg. Raises ValueError if it isn't one."""
    cp = configparser.ConfigParser(interpolation=None, strict=False, delimiters=("=",))
    cp.optionxform = str
    try:
        cp.read_string(text)
    except configparser.Error as exc:
        raise ValueError(f"not a QIDI filament list: {exc}") from exc
    t = Table()
    for sec in cp.sections():
        m = re.fullmatch(r"fila(\d+)", sec)
        if m:
            name = (cp[sec].get("filament") or "").strip()
            if name:
                t.materials[int(m.group(1))] = name
    for key, value in (cp["colordict"].items() if cp.has_section("colordict") else []):
        h = value.strip().lstrip("#")
        if key.strip().isdigit() and re.fullmatch(r"[0-9A-Fa-f]{6}", h):
            t.colors[int(key)] = h.upper()
    for key, value in (cp["vendor_list"].items() if cp.has_section("vendor_list") else []):
        if key.strip().isdigit() and value.strip():
            t.vendors[int(key)] = value.strip()
    if not (t.materials and t.colors and t.vendors):
        raise ValueError("no [filaN], [colordict] or [vendor_list] sections found: is this officiall_filas_list.cfg?")
    return t


class TagStore:
    """The uploaded cfg, kept in <data>/qidi/ and re-read when the file changes."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "qidi" / CFG_NAME
        self._cache: tuple[float, Table] | None = None

    def save(self, text: str) -> Table:
        table = parse_cfg(text)                        # refuse junk before it replaces a good file
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")
        self._cache = (self.path.stat().st_mtime, table)
        return table

    def table(self) -> Table | None:
        if not self.path.exists():
            return None
        mtime = self.path.stat().st_mtime
        if self._cache is None or self._cache[0] != mtime:
            try:
                self._cache = (mtime, parse_cfg(self.path.read_text(encoding="utf-8", errors="replace")))
            except ValueError:
                return None
        return self._cache[1]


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


def nearest_color(rgb: str, palette: dict[int, str]) -> tuple[int, float]:
    """(color number, delta E) of the palette color closest to rgb."""
    best = min(palette, key=lambda n: delta_e(rgb, palette[n]))
    return best, delta_e(rgb, palette[best])


def tag_color(spool: dict, palette: dict[int, str] | None = None) -> str:
    """The one color (RRGGBB) a spool's tag gets, "" if it has none. Of several: the one chosen before, else the one
    already on its QIDI tag, else the first that isn't black, white or gray, as those are the least telling."""
    colors = [c.lstrip("#")[:6] for c in spool_colors(spool)]
    if len(colors) < 2:
        return colors[0] if colors else ""
    chosen = (extra_value(spool, COLOR_KEY) or "").upper()
    if chosen in colors:
        return chosen
    written = extra_value(spool, EXTRA_KEY) or ""
    if palette and re.fullmatch(r"[0-9A-Fa-f]{6}", written):
        on_tag = next((c for c in colors if nearest_color(c, palette)[0] == int(written[2:4], 16)), None)
        if on_tag:
            return on_tag
    return next((c for c in colors if math.hypot(*_lab(c)[1:]) > GRAY), colors[0])


# ---- material: Spoolman's material + name -> a name in the printer's list ----------------
# First match wins. Each rule: (base material pattern, words in the spool's text, cfg names to try in order).
_RULES: list[tuple[str, str, list[str]]] = [
    (r"^PLA", r"\bcf\b|carbon", ["PLA-CF"]),
    (r"^PLA", r"wood", ["PLA-Wood"]),
    (r"^PLA", r"matte", ["PLA Matte", "PLA Matte Basic"]),
    (r"^PLA", r"silk", ["PLA Silk"]),
    (r"^PLA", r"metal", ["PLA Metal"]),
    (r"^PLA", r"galaxy", ["PLA Galaxy"]),
    (r"^PLA", r"sparkle|glitter|twinkl", ["PLA Sparkle"]),
    (r"^PLA", r"rapido|high.?speed|hyper|\bhs\b", ["PLA Rapido"]),
    (r"^PLA\+|^PLA.*\bplus\b|^PLA.*pro\b", r"", ["PLA+"]),
    (r"^PLA", r"\+", ["PLA+"]),
    (r"^PLA", r"", ["PLA Basic"]),
    (r"^PET-?G", r"\bcf\b|carbon", ["PETG-CF"]),
    (r"^PET-?G", r"\bgf\b|glass", ["PETG-GF"]),
    (r"^PET-?G", r"tough", ["PETG-Tough"]),
    (r"^PET-?G", r"rapido|high.?speed|hyper|\bhs\b", ["PETG Rapido"]),
    (r"^PET-?G", r"translucent|transparent|clear", ["PETG Translucent"]),
    (r"^PET-?G", r"", ["PETG Basic"]),
    (r"^PCTG", r"", ["PCTG", "PETG Basic"]),
    (r"^ABS\+", r"", ["ABS+", "ABS"]),
    (r"^ABS", r"\+", ["ABS+", "ABS"]),
    (r"^ABS", r"\bgf\b|glass", ["ABS-GF"]),
    (r"^ABS", r"metal", ["ABS-Metal"]),
    (r"^ABS", r"rapido|high.?speed|hyper|\bhs\b", ["ABS Rapido"]),
    (r"^ABS", r"", ["ABS"]),
    (r"^ASA", r"\bcf\b|carbon", ["ASA-CF"]),
    (r"^ASA", r"aero", ["ASA-Aero"]),
    (r"^ASA", r"", ["ASA"]),
    (r"^TPU", r"aero", ["TPU-Aero"]),
    (r"^TPU", r"95a|\bhf\b|high.?flow", ["TPU 95A-HF", "TPU"]),
    (r"^TPU", r"", ["TPU"]),
    (r"^PVA", r"", ["PVA"]),
    (r"^PC$", r"", ["PC"]),
    (r"^PA|NYLON", r"\bcf\b|carbon", ["PA6-CF", "PA12-CF"]),
    (r"^PA|NYLON", r"", ["PA", "UltraPA"]),
]


def pick_material(material: str, text: str, table: Table) -> tuple[int | None, str]:
    """(material number, why) for a Spoolman material ("PLA") and the words around it (type + color name)."""
    base = (material or "").strip().upper().replace(" ", "")
    hay = f"{material} {text}".lower()
    for pat, words, names in _RULES:
        if re.search(pat, base) and re.search(words, hay):
            for name in names:
                n = table.material_by_name(name)
                if n is not None:
                    return n, f"{material or '?'} → {name}"
    return None, f"no entry in the list for {material or 'this material'}"


# ---- vendor ------------------------------------------------------------------------------
_VENDOR_ALIASES = {"qiditech": "qidi", "bambu": "bambulab", "siraya": "sirayatech", "marswork": "marswork",
                   "marsworks": "marswork", "amazonbasic": "amazonbasics"}


def _norm(name: str) -> str:
    n = re.sub(r"[^a-z0-9]", "", name.lower())
    return _VENDOR_ALIASES.get(n, n)


def pick_vendor(name: str, table: Table) -> int | None:
    want = _norm(name or "")
    if not want:
        return None
    norm = {n: _norm(v) for n, v in table.vendors.items()}
    for n, v in norm.items():
        if v == want:
            return n
    for n, v in norm.items():                      # "Polymaker Inc" vs "Polymaker"
        if len(v) >= 4 and len(want) >= 4 and (v in want or want in v):
            return n
    return None


# ---- one spool's tag ----------------------------------------------------------------------
def tag_hex(material: int, color: int, vendor: int) -> str:
    for what, v in (("material", material), ("color", color), ("vendor", vendor)):
        if not 0 <= v <= 255:
            raise ValueError(f"{what} number {v} doesn't fit in a byte")
    return f"{material:02X}{color:02X}{vendor:02X}" + "00" * 13


def mct_dump(material: int, color: int, vendor: int) -> str:
    """An MIFARE Classic Tool dump (.mct) of a blank 1K tag with block 4 set. Block 0 is left zero: MCT doesn't
    write it, and it holds the tag's own UID. The trailers are the factory ones, so use it on tags that still have them."""
    lines = []
    for sector in range(16):
        lines.append(f"+Sector: {sector}")
        blocks = ["00" * 16] * 3
        if sector == 1:
            blocks[0] = tag_hex(material, color, vendor)
        lines += blocks + [TRAILER]
    return "\n".join(lines) + "\n"


def suggest(spool: dict, table: Table, links: dict[int, str] | None = None, tdfp_color: str = "") -> dict:
    """What a spool's tag should hold, and why, or what is missing."""
    f = spool.get("filament") or {}
    lb = spool_labels.from_spool(spool, tdfp_color)
    notes: list[str] = []

    mat, why = pick_material(f.get("material") or "", f"{lb['material']} {f.get('name') or ''}", table)
    if mat is None:
        notes.append(why)
    elif mat > STOCK_MAX_MATERIAL:
        notes.append(f"material {mat} is past QIDI's 1-{STOCK_MAX_MATERIAL}; the printer may reject it")

    colors = spool_colors(spool)
    col, de, rgb = None, None, ""
    if colors:
        rgb = tag_color(spool, table.colors)
        col, de = nearest_color(rgb, table.colors)
        if len(colors) > 1:
            notes.append(f"several colors: #{rgb} is used")
        if de > COLOR_FAR:
            notes.append(f"nearest palette color is far off (ΔE {de:.0f})")
    else:
        notes.append("no color in Spoolman")

    brand = (f.get("vendor") or {}).get("name") or ""
    ven = pick_vendor(brand, table)
    if ven is None:
        notes.append(f"no vendor number for “{brand or 'no vendor'}”: add it to the list, or Generic is used")
        ven = 0 if 0 in table.vendors else None

    best = None
    if None not in (mat, col, ven):
        best = tag_hex(mat, col, ven)
    return {"material": mat, "material_why": why, "color": col, "color_rgb": rgb,
            "choices": {c: nearest_color(c, table.colors)[0] for c in dict.fromkeys(x.lstrip("#")[:6] for x in colors)}, "delta_e": None if de is None else round(de, 1),
            "vendor": ven, "brand": brand, "hex": best, "notes": notes}
