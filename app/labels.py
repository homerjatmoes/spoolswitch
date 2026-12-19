"""Slot QR labels (SVG, PNG, printable sheet)."""
from __future__ import annotations

import io
from html import escape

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


def sheet_html(items: list[tuple[str, str, str]], warn_url: bool) -> str:
    """items: (url, title, subtitle)."""
    cells = "".join(f'<div class="c">{label_svg(u, t, s)}</div>' for u, t, s in items)
    warn = ('<p class="warn">PUBLIC_URL is not set, so these QR codes point at the address '
            'you opened this page from. Set PUBLIC_URL to your HTTPS address before printing.</p>'
            if warn_url else "")
    return f"""<!doctype html><meta charset="utf-8"><title>SpoolSwitch slot labels</title>
<link rel="icon" href="/static/icons/favicon.ico">
<style>
body{{font-family:sans-serif;margin:16px}} .warn{{background:#fee;border:1px solid #c33;padding:8px}}
.g{{display:flex;flex-wrap:wrap;gap:6mm}} .c{{border:1px dashed #aaa;padding:2mm;line-height:0}}
@media print{{.warn,.hint{{display:none}} body{{margin:0}}}}
</style>
<h1 class="hint" style="display:flex;align-items:center;gap:10px"><img src="/static/icons/icon-192.png" width="40" height="40" alt="">SpoolSwitch slot labels</h1>
<p class="hint">Print at 100% scale, cut on the dashed lines, stick one next to each slot.</p>
{warn}<div class="g">{cells}</div>"""
