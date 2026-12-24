"""Slot QR labels (SVG, PNG, printable sheet)."""
from __future__ import annotations

import io
from html import escape
from pathlib import Path

from . import __version__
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


def label_thermal(url: str, printer: str, slot: str) -> bytes:
    """PNG at 203 dpi."""
    buf = io.BytesIO()
    thermal_image(url, printer, slot).save(buf, "PNG", dpi=(THERMAL_DPI, THERMAL_DPI))
    return buf.getvalue()


def labels_pdf(images: list[Image.Image], width_mm: float = 40, height_mm: float = 30) -> bytes:
    """One label per page, page size exactly width x height mm (for Labelife bulk printing)."""
    w, _ = images[0].size
    res = w / (width_mm / 25.4)  # e.g. 320 px over 40 mm -> 203.2 dpi -> exact page size
    buf = io.BytesIO()
    images[0].save(buf, "PDF", resolution=res, save_all=True, append_images=images[1:],
                   title="SpoolSwitch slot labels", author="SpoolSwitch")
    return buf.getvalue()


def thermal_image(url: str, printer: str, slot: str, width_mm: float = 40, height_mm: float = 30) -> Image.Image:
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
    return img


def sheet_html(groups: list[tuple[str, str, list[tuple[str, str]]]], warn_url: bool) -> str:
    """groups: (printer name, printer key, [(slot key, caption)]). Labels download as 40x30 mm PNG or PDF."""
    sections = []
    for name, pkey, items in groups:
        cells = "".join(
            f'<div class="lab"><a href="/labels/{escape(k)}.pdf?download=1" download="SpoolSwitch-{escape(k)}.pdf" '
            f'title="Download {escape(c)} as PDF"><img src="/labels/{escape(k)}.png" alt="{escape(c)}"></a>'
            f'<small>{escape(c)}</small><span class="dl">'
            f'<a href="/labels/{escape(k)}.aml" download="SpoolSwitch-{escape(k)}.aml">AML</a>'
            f'<a href="/labels/{escape(k)}.pdf?download=1" download="SpoolSwitch-{escape(k)}.pdf">PDF</a>'
            f'<a href="/labels/{escape(k)}.png?download=1" download="SpoolSwitch-{escape(k)}.png">PNG</a></span></div>'
            for k, c in items)
        sections.append(
            f'<section class="printer"><header><span class="n">{escape(name)}</span><span class="secs">'
            f'<a class="sec" href="/labels/printer/{escape(pkey)}.aml.zip" download="SpoolSwitch-{escape(pkey)}-labels-aml.zip">'
            f'AML ZIP</a>'
            f'<a class="sec" href="/labels/printer/{escape(pkey)}.pdf" download="SpoolSwitch-{escape(pkey)}-labels.pdf">'
            f'PDF · {len(items)} labels</a></span></header><div class="grid">{cells}</div></section>')
    warn = ('<div class="warn">PUBLIC_URL is not set, so these QR codes point at the address '
            'you opened this page from. Set PUBLIC_URL to your HTTPS address before printing.</div>'
            if warn_url else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#1e2747">
<title>SpoolSwitch · Slot labels</title>
<link rel="icon" href="/static/icons/favicon.ico" sizes="any">
<link rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png">
<link rel="manifest" href="/static/manifest.webmanifest">
<style>
:root{{--bg:#121829;--card:#1c2440;--line:#2d3961;--fg:#eef1f8;--dim:#93a0bf;--acc:#2dd4bf;--hot:#ff7f3f;--bad:#ff5d5d}}
*{{box-sizing:border-box}}
body{{margin:0;background:linear-gradient(160deg,#212d4f,#121829 340px) no-repeat,var(--bg);color:var(--fg);
 font:16px/1.35 system-ui,sans-serif;padding:12px max(12px,env(safe-area-inset-right)) 40px;max-width:980px;margin-inline:auto}}
h1{{font-size:20px;margin:4px 0 12px;display:flex;justify-content:space-between;align-items:center}}
.brand{{display:flex;align-items:center;gap:10px;color:inherit;text-decoration:none}}.brand img{{width:36px;height:36px}}
.brand em{{font-style:normal;color:var(--hot)}}
h1 a.back{{font-size:13px;font-weight:400}}
h2{{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);margin:18px 0 6px}}
a{{color:var(--acc)}}
.hint{{color:var(--dim);font-size:14px;margin:0 0 10px}}
.pri{{display:inline-block;background:var(--acc);color:#0e1424;font-weight:600;padding:10px 14px;border-radius:10px;text-decoration:none}}
.warn{{background:#3a2024;border:1px solid var(--bad);border-radius:10px;padding:10px;font-size:14px;margin-bottom:10px}}
.printer{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px;margin-bottom:10px}}
.printer header{{display:flex;justify-content:space-between;align-items:center;gap:8px;font-weight:600;margin-bottom:8px}}
.sec{{font-weight:500;font-size:13px;text-decoration:none;border:1px solid var(--line);border-radius:8px;padding:6px 10px;white-space:nowrap}}
.sec:hover{{border-color:var(--acc)}}.secs{{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}}
.row{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px}}
.alt{{display:inline-block;background:var(--card);border:1px solid var(--line);color:var(--fg);padding:10px 14px;border-radius:10px;text-decoration:none}}
.dl{{display:flex;justify-content:center;gap:12px;margin-top:4px;font-size:13px}}.dl a{{text-decoration:none}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px}}
.lab{{display:block;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:8px;text-align:center;color:var(--fg);text-decoration:none}}
.lab:hover,.lab:focus-within{{border-color:var(--acc)}}
.lab img{{display:block;width:100%;aspect-ratio:4/3;background:#fff;border-radius:4px;image-rendering:pixelated}}
.lab small{{display:block;margin-top:6px;font-size:13px;color:var(--dim)}}
</style></head><body>
<div id="top" data-tab="labels"></div><script src="/static/nav.js?v={__version__}"></script>
<p class="hint">40 × 30 mm thermal labels at 203 dpi (Phomemo M200 and similar). Tap a label to download it as a PDF,
or use <b>AML</b> to open it in Labelife as a label file. PDFs have one 40 × 30 mm label per page: open them in Labelife
to print one or many at once, at 100%.</p>
{warn}<div class="row"><a class="pri" href="/labels.pdf" download="SpoolSwitch-slot-labels.pdf">All labels (PDF)</a>
<a class="alt" href="/labels.aml.zip" download="SpoolSwitch-slot-labels-aml.zip">All labels (AML ZIP)</a>
<a class="alt" href="/labels.zip" download="SpoolSwitch-slot-labels.zip">All labels (PNG ZIP)</a></div>
{"".join(sections)}
</body></html>"""
