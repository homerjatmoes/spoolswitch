"""Spool labels (40x30 and 50x30 mm): brand logo, type, color name, temperatures and a QR code, as PNG or Labelife .aml.

The QR code is Spoolman's own (WEB+SPOOLMAN:S-<id>), which SpoolSwitch and Spoolman both scan.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import qrcode
from PIL import Image, ImageDraw, ImageFont
from qrcode.constants import ERROR_CORRECT_M

log = logging.getLogger("spoolswitch.spool_labels")
FONTS = Path(__file__).parent / "fonts"

SIZES = {"40x30": (40, 30), "50x30": (50, 30)}      # mm
PX = 20                  # px per mm, the same as 3DFP's .aml labels
LEFT = 28
# QR square size in px. 2.5 px is one dot on a 203 dpi printer, so these are exactly 4 and 5 dots
QR_MODULE = {"40x30": 10, "50x30": 12.5}


# ---- brand logos ------------------------------------------------------------------------
# Label logos: one uploaded or put in the data folder wins; then the few in app/logos/ (brands that repo lacks,
# prepared for this app by its owner); then 3D Filament Profiles' public repo, downloaded when first needed.
# Logos are their brands' trademarks, shown only to name the brand on a spool's label.
LOGO_URL = "https://raw.githubusercontent.com/MarksMakerSpace/filament-profiles/main/logos/label/{}.png"
LOGO_MAX_BYTES = 2_000_000
BUNDLED_LOGOS = Path(__file__).parent / "logos"
# Spoolman manufacturer name -> logo file name, where they differ
LOGO_ALIASES = {"qidi": "qidi-tech", "bambu": "bambu-lab", "bambulab": "bambu-lab", "marsworks": "marswork"}


def logo_slug(brand: str) -> str:
    slug = re.sub(r"[^a-z0-9-]", "", re.sub(r"[\s_]+", "-", brand.strip().lower()))
    return LOGO_ALIASES.get(slug, slug)


class Logos:
    """<data>/logos/<brand>.png. A file put there by hand is used as is, so it adds or replaces a logo."""

    def __init__(self, http: httpx.AsyncClient, folder: Path) -> None:
        self.http, self.folder = http, folder
        self._skip: dict[str, float] = {}      # brands without a logo -> when to ask again

    async def get(self, brand: str) -> Image.Image | None:
        slug = logo_slug(brand)
        if not slug:
            return None
        path = self.folder / f"{slug}.png"
        if not path.exists():
            bundled = BUNDLED_LOGOS / f"{slug}.png"
            if bundled.exists():
                path = bundled
            elif not await self._download(slug, path):
                return None
        try:
            logo = Image.open(path).convert("RGBA")
        except (OSError, SyntaxError) as exc:
            log.warning("logo %s can't be read: %s", path, exc)
            return None
        flat = Image.new("RGBA", logo.size, "white")
        flat.alpha_composite(logo)
        return flat.convert("L")

    def put(self, brand: str, data: bytes) -> Path:
        """Save an uploaded logo for a brand as <slug>.png, cleaned up the way the logo repo asks: black on a
        transparent background, trimmed, 400 px wide. Replaces any logo the brand had."""
        slug = logo_slug(brand)
        if not slug:
            raise ValueError("no brand name")
        img = clean_logo(data)
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{slug}.png"
        img.save(path)
        self._skip.pop(slug, None)
        return path

    def remove(self, brand: str) -> bool:
        """Delete a brand's own logo file. A logo bundled with the app, or the repo's, is then used again."""
        slug = logo_slug(brand)
        path = self.folder / f"{slug}.png"
        self._skip.pop(slug, None)
        if path.exists():
            path.unlink()
            return True
        return False

    def path(self, brand: str) -> Path | None:
        for p in (self.folder / f"{logo_slug(brand)}.png", BUNDLED_LOGOS / f"{logo_slug(brand)}.png"):
            if p.exists():
                return p
        return None

    async def _download(self, slug: str, path: Path) -> bool:
        if self._skip.get(slug, 0) > time.time():
            return False
        wait = 600.0                           # GitHub unreachable: soon again
        try:
            r = await self.http.get(LOGO_URL.format(slug), timeout=8)
            if r.status_code == 200 and len(r.content) <= LOGO_MAX_BYTES:
                Image.open(io.BytesIO(r.content)).verify()
                self.folder.mkdir(parents=True, exist_ok=True)
                path.write_bytes(r.content)
                return True
            if r.status_code == 404:
                wait = 86400.0
        except (httpx.HTTPError, OSError, SyntaxError) as exc:
            log.info("logo %s: %s", slug, exc)
        self._skip[slug] = time.time() + wait
        return False


LOGO_WIDTH = 400


def clean_logo(data: bytes) -> Image.Image:
    """Any picture of a logo -> black on transparent, trimmed, LOGO_WIDTH px wide (the logo repo's label spec).
    Light parts (white or a light background) become transparent; dark parts black, keeping soft edges."""
    if len(data) > LOGO_MAX_BYTES * 3:
        raise ValueError("picture is too big (6 MB at most)")
    try:
        src = Image.open(io.BytesIO(data))
        src.load()
    except (OSError, SyntaxError) as exc:
        raise ValueError(f"not a picture this can read ({exc})") from None
    rgba = src.convert("RGBA")
    flat = Image.new("RGBA", rgba.size, "white")
    flat.alpha_composite(rgba)
    gray = flat.convert("L")
    # darkness -> opacity, with near-white dropped and near-black made solid so edges stay crisp when printed
    alpha = gray.point(lambda v: 0 if v > 235 else 255 if v < 60 else round((235 - v) * 255 / 175))
    box = alpha.getbbox()
    if not box:
        raise ValueError("the picture has no dark parts to use as a logo")
    alpha = alpha.crop(box)
    if alpha.width != LOGO_WIDTH:
        alpha = alpha.resize((LOGO_WIDTH, max(1, round(alpha.height * LOGO_WIDTH / alpha.width))), Image.LANCZOS)
    out = Image.new("RGBA", alpha.size, (0, 0, 0, 0))
    out.putalpha(alpha)
    return out


# ---- filament type and color name ----------------------------------------------------------
# Spoolman keeps "High Speed Gray Blue" as one name. The leading words that say what kind of filament it is
# go on the material line; the rest is the manufacturer's color name.
# Not in the list on purpose, because they are more often part of the color name:
# Translucent, Transparent, Clear, Neon, Pastel, Pearl, Metallic, Dark, Light.
TYPE_PHRASES = ["high speed", "high flow", "glow in the dark", "dual color", "dual matte", "dual silk", "tri color",
                "multi color", "color change", "for production", "carbon fiber", "glass fiber", "heat resistant",
                "easy glow", "turbo rapid", "special edition"]
TYPE_WORDS = set("""basic matte matt silk silk+ satin glossy gloss glow luminous marble wood galaxy glitter sparkle
    rainbow gradient chameleon thermochromic tough tough+ pro plus premium standard professional economy eco lite
    easy rapid rapido hyper hs hf ht lw cf gf fr esd aero pure metal refill recycled flexible turbo super air rock
    high-speed high-flow dual-color tri-color multi-color 2.0 v2 95a 90a 85a 98a cr-wood stardust soleyin ender
    polylite polymax polysonic polyterra polymaker panchroma polycast polysmooth""".split())
AFTER_MATERIAL = {"translucent", "transparent", "metallic", "neon", "pastel", "pearl", "aero", "classic", "cream"}
_M = r"(r|e|a)?(pla|petg|pet|pctg|abs|asa|tpu|tpe|peba|hips|pva|pvb|pc|pp|peek|pei|pps|ppa|pa\d*|paht|nylon)(\d+a)?\+?"
MATERIAL = re.compile(rf"([a-z0-9]+[-/])*{_M}([-/+][a-z0-9]+)*", re.I)      # PLA+, HT-PLA-GF, PC/ABS-FR


def split_name(name: str, material: str, own_type: str = "", own_color: str = "") -> tuple[str, str]:
    """(material line, color name): "PLA+" + "High Speed Gray Blue" -> ("PLA+ High Speed", "Gray Blue").
    own_type is the type typed in by hand in Spoolman; it always wins. own_color is the color name 3DFP gives the
    linked spool; it's used when the name in Spoolman still ends with it."""
    name = name.replace("-- Other --", " ")            # 3DFP's "no type"
    words, theirs = name.split(), own_color.split()
    plain = [w.lower().strip("™®") for w in words]
    n = 0
    if own_type:
        t = own_type.lower().split()
        n = len(t) if plain[:len(t)] == t else 0
        kind = own_type.split()
    elif theirs and [w.lower() for w in words[-len(theirs):]] == [w.lower() for w in theirs]:
        n = len(words) - len(theirs)
        kind = words[:n]
    else:
        # "Muted Matte PLA Red": everything up to the material word is the type
        n = max((i + 1 for i, w in enumerate(plain[:-1]) if MATERIAL.fullmatch(w)), default=0)
        if n and n + 1 < len(words) and plain[n] in AFTER_MATERIAL:     # "PETG Translucent Red"
            n += 1
        while n < len(words):
            step = next((len(p.split()) for p in TYPE_PHRASES if plain[n:n + len(p.split())] == p.split()), 0)
            if not step and plain[n] in TYPE_WORDS:
                step = 1
            if not step:
                break
            if n + step >= len(words):       # always leave something for the color name
                break
            n += step
        kind = words[:n]
    kind = [w for w in kind if w.lower() != material.lower()]      # don't print the material twice
    named = any(MATERIAL.fullmatch(w) and material.lower() in w.lower() for w in kind)     # "PLA+", "CR-PETG"
    return " ".join(kind if named else [material, *kind]).strip(), " ".join(words[n:])


# ---- drawing ----------------------------------------------------------------------------
def font(px: int, bold: bool = False):
    return ImageFont.truetype(str(FONTS / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), px)


def fit(text: str, max_w: int, start: int, smallest: int, bold: bool = False):
    for px in range(start, smallest, -1):
        f = font(px, bold)
        if f.getlength(text) <= max_w:
            return f
    return font(smallest, bold)


def clip(text: str, f, max_w: int) -> str:
    if f.getlength(text) <= max_w:
        return text
    while text and f.getlength(text + "…") > max_w:
        text = text[:-1]
    return text.rstrip() + "…"


def name_lines(text: str, max_w: int) -> tuple[list[str], ImageFont.FreeTypeFont]:
    """One big line if it fits, otherwise the most even two-line split."""
    f = fit(text, max_w, 56, 43, bold=True)
    words = text.split()
    if f.getlength(text) <= max_w or len(words) < 2:
        return [clip(text, f, max_w)], f
    splits = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1, len(words))]
    pair = min(splits, key=lambda p: max(f.getlength(p[0]), f.getlength(p[1])))
    f = fit(max(pair, key=f.getlength), max_w, 44, 28, bold=True)
    return [clip(p, f, max_w) for p in pair], f


def render(label: dict, size: str = "40x30", logo: Image.Image | None = None) -> Image.Image:
    W, H = (mm * PX for mm in SIZES[size])
    RIGHT = W - LEFT
    module = QR_MODULE[size]
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)

    # brand: logo, or its name
    brand = label["brand"] or "Unknown"
    if logo:
        scale = min((RIGHT - LEFT) / logo.width, 100 / logo.height)
        logo = logo.resize((round(logo.width * scale), round(logo.height * scale)), Image.LANCZOS)
        img.paste(logo, (LEFT, 20 + (100 - logo.height) // 2))
    else:
        d.text((LEFT, 70), brand, font=fit(brand, RIGHT - LEFT, 84, 36, True), fill=0, anchor="lm")

    # material bar, color code beside it
    codes = [f"#{c}" for c in label["colors"][:3]]      # several colors are stacked
    code_font = font({0: 44, 1: 44, 2: 32}.get(len(codes), 24))
    code_w = round(max((code_font.getlength(c) for c in codes), default=0))
    bar_right = RIGHT - code_w - 20 if codes else RIGHT
    d.rectangle([LEFT, 128, bar_right, 199], fill=0)
    mat = label["material"] or "?"
    mat_font = fit(mat, bar_right - LEFT - 24, 48, 24, True)
    d.text((LEFT + 12, 164), clip(mat, mat_font, bar_right - LEFT - 24), font=mat_font, fill=255, anchor="lm")
    for i, c in enumerate(codes):
        d.text((RIGHT, 164 + (i - (len(codes) - 1) / 2) * 72 / len(codes)), c, font=code_font, fill=0, anchor="rm")

    # filament name
    lines, f = name_lines(label["name"], RIGHT - LEFT)
    y = 242 if len(lines) == 1 else 227
    for line in lines:
        d.text((LEFT, y), line, font=f, fill=0, anchor="lm")
        y += 48

    # QR, bottom right
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, border=0, box_size=1)
    qr.add_data(label["qr"])
    qr.make(fit=True)
    m = qr.get_matrix()
    side = round(len(m) * module)
    ox, oy = RIGHT - side, H - 22 - side
    for r, row in enumerate(m):
        for c, on in enumerate(row):
            if on:
                d.rectangle([round(ox + c * module), round(oy + r * module),
                             round(ox + (c + 1) * module) - 1, round(oy + (r + 1) * module) - 1], fill=0)

    # details, bottom left; empty ones are left out
    rows = [(k, v) for k, v in label["rows"] if v]
    if size == "40x30":
        rows = [x for x in rows if x[0] != "Filament ID"]      # no room for a fifth row
    room = ox - 40 - LEFT
    y = H - 22 - 24 - 50 * (len(rows) - 1)
    for k, v in rows:
        d.text((LEFT, y), k, font=font(36), fill=0, anchor="lm")
        vf = fit(v, room - 220, 38, 22, True)
        d.text((LEFT + 220, y), clip(v, vf, room - 220), font=vf, fill=0, anchor="lm")
        y += 50

    return img.point(lambda p: 255 if p >= 128 else 0)   # pure black and white: nothing for the printer to dither


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.convert("RGBA").save(buf, "PNG", dpi=(508, 508))   # 20 px per mm
    return buf.getvalue()


def aml_bytes(png: bytes, name: str, w: float, h: float) -> bytes:
    """A Labelife file: one page holding one full-size image. Same fields as 3DFP's .aml (LPAPI 1.6)."""
    def add(parent, **fields):
        for tag, text in fields.items():
            ET.SubElement(parent, tag).text = str(text)

    root = ET.Element("LPAPI", version="1.6")
    add(root, labelName=name, paperName="Custom Label", isPrintHorizontal=0,
        labelHeight=f"{h:.3f}", labelWidth=f"{w:.3f}", validBoundsX=1, validBoundsY=1,
        validBoundsWidth=f"{w - 2:g}", validBoundsHeight=f"{h - 2:g}", paperType=0,
        paperBackground="#ffffff", paperForeground="#000000",
        DisplaySize_mm=f"{w:.2f}mm * {h:.2f}mm", DisplaySize_in=f"{w / 25.4:.3f}inch * {h / 25.4:.3f}inch",
        isRotate180=0, isBannerMode=0, isCustomSize=0, leftBlank=0, rightBlank=0, upBlank=0, downBlank=0,
        typeName=f"White-{w:g}{h:g}", showDisplayMm=f"{w:.1f}mm * {h:.1f}mm",
        showDisplayIn=f"{w / 25.4:.2f}inch * {h / 25.4:.2f}inch")
    page = ET.SubElement(ET.SubElement(root, "contents"), "WdPage")
    add(page, masksToBoundsType=0, borderDisplay=0, isAutoHeight=0, lineType=0, borderWidth=1,
        borderColor="#000000", lockMovement=0)
    image = ET.SubElement(ET.SubElement(page, "contents"), "Image")   # the image goes in the page's own <contents>
    add(image, lineType=0, content=base64.b64encode(png).decode("ascii"), height=f"{h:.3f}", width=f"{w:.3f}",
        y="0.000", x="0.000", orientation="0.000000", lockMovement=0, borderDisplay=0,
        borderHeight="0.7055555449591742", borderColor="#000000", id=2150144943, objectId=2153023841,
        imageEffect=0, antiColor=0, isRatioScale=1, imageType=0, isMirror=0, isRedBlack=0)
    add(page, columnCount=0, isRibbonLabel=0)
    ET.indent(root, "    ")
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    return (head + ET.tostring(root, encoding="unicode") + "\n").encode("utf-8")


# ---- from Spoolman ----------------------------------------------------------------------
def temp(filament: dict, extra: str, setting: str) -> str:
    """A range from an extra field if there is one, otherwise Spoolman's own single temperature."""
    raw = (filament.get("extra") or {}).get(extra)
    try:
        val = json.loads(raw) if raw else None
    except ValueError:
        val = None
    if isinstance(val, list) and len(val) == 2 and None not in val:
        return f"{val[0]}°C" if val[0] == val[1] else f"{val[0]}-{val[1]}°C"
    t = filament.get(setting)
    return f"{t}°C" if t else ""


def text_field(filament: dict, key: str) -> str:
    raw = (filament.get("extra") or {}).get(key)      # Spoolman keeps extra fields as JSON text
    try:
        return str(json.loads(raw) or "").strip() if raw else ""
    except ValueError:
        return ""


def from_spool(s: dict, tdfp_color: str = "") -> dict:
    """What goes on a spool's label. tdfp_color: the color name of the 3DFP spool linked to it, if any."""
    f = s["filament"]
    colors = [c.strip().lstrip("#").upper()[:6]
              for c in (f.get("multi_color_hexes") or f.get("color_hex") or "").split(",") if c.strip()]
    grams = s.get("initial_weight") or f.get("weight")
    name = f.get("name") or f"Spool {s['id']}"
    material, color = split_name(name, f.get("material") or "", text_field(f, "label_type"), tdfp_color)
    return {
        "brand": (f.get("vendor") or {}).get("name") or "",
        "material": material,
        "name": color,
        "colors": colors,
        "full_name": name,
        "qr": f"WEB+SPOOLMAN:S-{s['id']}",      # read by both SpoolSwitch and Spoolman
        "rows": [("Nozzle", temp(f, "nozzle_temp", "settings_extruder_temp")),
                 ("Bed", temp(f, "bed_temp", "settings_bed_temp")),
                 ("Weight", f"{grams:g} g" if grams else ""),
                 ("Filament ID", str(f.get("id") or "")),
                 ("Spool ID", str(s["id"]))],
    }


def notes(label: dict, has_logo: bool) -> list[str]:
    """What is missing on a label."""
    out = [] if has_logo else ["no logo"]
    missing = [k.lower() for k, v in label["rows"] if not v and k in ("Nozzle", "Bed")]
    if missing:
        out.append("no " + " or ".join(missing) + " temperature")
    if not label["colors"]:
        out.append("no color code")
    return out


def file_name(spool_id: int, label: dict, size: str) -> str:
    text = f"spool-{spool_id}-{label['brand']}-{label['material']}-{label['name']}"
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-") + f"-{size}"
