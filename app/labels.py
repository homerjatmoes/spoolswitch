"""Slot QR labels (SVG, PNG, printable sheet)."""
from __future__ import annotations

import io
from html import escape
from pathlib import Path

import qrcode
from PIL import Image, ImageDraw, ImageFont
from qrcode.constants import ERROR_CORRECT_M

QUIET = 3


def _matrix(url: str) -> list[list[bool]]:
    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, border=0, box_size=1)
    qr.add_data(url)
    qr.make(fit=True)
    return qr.get_matrix()


def label_svg(url: str, title: str, subtitle: str = "", width_mm: float = 32) -> str:
    m = _matrix(url)
    n = len(m)
    size = n + 2 * QUIET
    cap = 7 if subtitle else 5.5
    h = size + cap
    path = []
    for y, row in enumerate(m):
        x = 0
        while x < n:  # merge horizontal runs
            if row[x]:
                start = x
                while x < n and row[x]:
                    x += 1
                path.append(f"M{start + QUIET},{y + QUIET}h{x - start}v1h-{x - start}z")
            else:
                x += 1
    fs = min(4.2, (size * 1.5) / max(len(title), 1))
    sub = (f'<text x="{size/2}" y="{size + 5.6}" text-anchor="middle" font-size="1.9" '
           f'font-family="sans-serif" fill="#444">{escape(subtitle)}</text>') if subtitle else ""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {h}" '
        f'width="{width_mm}mm" height="{width_mm * h / size:.1f}mm">'
        f'<rect width="{size}" height="{h}" fill="#fff"/>'
        f'<path d="{"".join(path)}" fill="#000"/>'
        f'<text x="{size/2}" y="{size + 3.2}" text-anchor="middle" font-size="{fs:.2f}" '
        f'font-weight="bold" font-family="sans-serif">{escape(title)}</text>{sub}</svg>'
    )


def label_png(url: str, title: str, subtitle: str = "", box: int = 14) -> bytes:
    m = _matrix(url)
    n = len(m)
    q = QUIET * box
    side = n * box + 2 * q
    cap = int(box * (6 if subtitle else 4.5))
    img = Image.new("RGB", (side, side + cap), "white")
    d = ImageDraw.Draw(img)
    for y, row in enumerate(m):
        for x, v in enumerate(row):
            if v:
                d.rectangle([q + x * box, q + y * box, q + (x + 1) * box - 1, q + (y + 1) * box - 1], fill="black")

    def font(px: int):
        try:
            return ImageFont.load_default(size=px)
        except TypeError:  # very old Pillow
            return ImageFont.load_default()

    d.text((side / 2, side - q / 3), title, fill="black", font=font(int(box * 2.6)), anchor="mm")
    if subtitle:
        d.text((side / 2, side + box * 3.6), subtitle, fill="#444", font=font(int(box * 1.5)), anchor="mm")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ---- Thermal labels (Phomemo / Labelife, 40 x 30 mm at 203 dpi) --------------------------
THERMAL_DPI = 203
FONT = Path(__file__).parent / "fonts" / "DejaVuSansCondensed-Bold.ttf"


def _mm(mm: float, dpi: int = THERMAL_DPI) -> int:
    return round(mm * dpi / 25.4)


def _font(px: int):
    try:
        return ImageFont.truetype(str(FONT), px)
    except OSError:
        return ImageFont.load_default(size=px)


def _fit(draw, text: str, max_w: int, start: int, min_px: int = 10):
    px = start
    while px > min_px:
        f = _font(px)
        l, t, r, b = draw.textbbox((0, 0), text, font=f)
        if r - l <= max_w:
            return f
        px -= 1
    return _font(min_px)


def label_thermal(url: str, printer: str, slot: str, width_mm: float = 40, height_mm: float = 30) -> bytes:
    """1-bit PNG at the printer's native 203 dpi: QR on the left, printer + slot on the right."""
    W, H = _mm(width_mm), _mm(height_mm)
    margin = _mm(1.5)
    m = _matrix(url)
    n = len(m) + 2 * 2                       # 2-module quiet zone (label edge adds more)
    box = max(1, (H - 2 * margin) // n)      # whole pixels per module: crisp on a thermal head
    qr = n * box
    img = Image.new("1", (W, H), 1)
    d = ImageDraw.Draw(img)
    ox, oy = margin - 2 * box // 2, (H - qr) // 2
    for y, row in enumerate(m):
        for x, v in enumerate(row):
            if v:
                x0, y0 = ox + (x + 2) * box, oy + (y + 2) * box
                d.rectangle([x0, y0, x0 + box - 1, y0 + box - 1], fill=0)
    tx = ox + qr                              # text column
    tw = W - tx - margin
    cx = tx + tw // 2
    f_name = _fit(d, printer, tw, _mm(5.5))
    f_slot = _fit(d, slot, tw, _mm(13))
    f_small = _fit(d, "SpoolSwitch", tw, _mm(2.4), 8)
    d.text((cx, _mm(3)), printer, font=f_name, fill=0, anchor="mt")
    d.text((cx, H // 2 + _mm(1)), slot, font=f_slot, fill=0, anchor="mm")
    d.text((cx, H - _mm(2.5)), "SpoolSwitch", font=f_small, fill=0, anchor="mb")
    buf = io.BytesIO()
    img.save(buf, "PNG", dpi=(THERMAL_DPI, THERMAL_DPI))
    return buf.getvalue()


def sheet_html(items: list[tuple[str, str, str]], warn_url: bool) -> str:
    """items: (slot key, title, printer name). Each label is a 40x30 mm PNG that downloads on click."""
    cells = "".join(
        f'<a class="c" href="/labels/{escape(k)}.png?download=1" download="SpoolSwitch-{escape(k)}.png" '
        f'title="Download {escape(t)} for Labelife"><img src="/labels/{escape(k)}.png" alt="{escape(t)}">'
        f'<span>{escape(t)}</span></a>' for k, t, _ in items)
    warn = ('<p class="warn">PUBLIC_URL is not set, so these QR codes point at the address '
            'you opened this page from. Set PUBLIC_URL to your HTTPS address before printing.</p>'
            if warn_url else "")
    return f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>SpoolSwitch slot labels</title>
<link rel="icon" href="/static/icons/favicon.ico">
<style>
body{{font-family:system-ui,sans-serif;margin:16px;background:#121829;color:#eef1f8}}
h1{{display:flex;align-items:center;gap:10px;font-size:20px}} a{{color:#2dd4bf}}
.warn{{background:#3a2024;border:1px solid #ff5d5d;padding:8px;border-radius:8px}}
.hint{{color:#93a0bf;max-width:46em}}
.g{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px;margin-top:12px}}
.c{{background:#1c2440;border:1px solid #2d3961;border-radius:10px;padding:10px;text-align:center;text-decoration:none;color:#eef1f8}}
.c:hover{{border-color:#2dd4bf}}
.c img{{width:100%;aspect-ratio:4/3;background:#fff;border-radius:4px;image-rendering:pixelated;display:block}}
.c span{{display:block;margin-top:6px;font-size:14px}}
.btn{{display:inline-block;background:#2dd4bf;color:#0e1424;font-weight:600;padding:10px 14px;border-radius:10px;text-decoration:none}}
</style>
<h1><img src="/static/icons/icon-192.png" width="40" height="40" alt="">Slot labels</h1>
<p class="hint">40 × 30 mm thermal labels at 203 dpi (Phomemo M200 and similar). Tap a label to download it,
then in Labelife create a 40 × 30 mm label, insert it as a picture and fill the label. Print at 100%.</p>
{warn}<p><a class="btn" href="/labels.zip" download="SpoolSwitch-slot-labels.zip">Download all (ZIP)</a></p>
<div class="g">{cells}</div>"""
