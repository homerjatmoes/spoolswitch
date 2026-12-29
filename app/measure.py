"""Color and transmission distance (TD, in mm) measured with a BIQU AJAX TD1S, saved on the filament in Spoolman.

The sensor is a USB serial device that the Measure page reads in the browser, so nothing here talks to it.
"""
from __future__ import annotations

import json
import re
import time

from .spoolman import Spoolman, extra_value, spool_colors, spool_label

TD_KEY, DATE_KEY = "td", "td_measured"       # filament extra fields; the 3DFP import already made "td"
FIELDS = [(TD_KEY, "HueForge TD", "float", "mm"), (DATE_KEY, "TD measured on", "text", None)]
TD_MAX = 200.0


def _td(filament: dict) -> float | None:
    try:
        return float(extra_value(filament, TD_KEY) or "")
    except ValueError:
        return None


class Measure:
    def __init__(self, spoolman: Spoolman) -> None:
        self.spoolman = spoolman

    async def rows(self) -> list[dict]:
        """Every filament in use, with its color and TD as they are in Spoolman."""
        found: dict[int, dict] = {}
        for s in await self.spoolman.spools():
            f = s.get("filament") or {}
            if f.get("id") is None:
                continue
            row = found.setdefault(f["id"], {"id": f["id"], "label": spool_label(s), "colors": spool_colors(s), "td": _td(f),
                                             "measured": extra_value(f, DATE_KEY) or "", "spools": []})
            row["spools"].append(s["id"])
        return sorted(found.values(), key=lambda r: r["label"].lower())

    async def save(self, filament_id: int, values: dict) -> dict:
        """Write the given ones of td, color and measured (a date; today unless given); None empties one. Returns what
        they were, which can be sent back to undo it."""
        td, color = values.get("td"), (values.get("color") or "").lstrip("#").upper()
        if not {"td", "color"} & set(values):
            raise ValueError("nothing to save")
        if td is not None and not 0 < td <= TD_MAX:
            raise ValueError(f"TD should be above 0 and at most {TD_MAX:.0f} mm")
        if color and not re.fullmatch(r"[0-9A-F]{6}([0-9A-F]{2})?", color):
            raise ValueError("the color should be six hex digits, like 66704E")
        f = next((s["filament"] for s in await self.spoolman.spools() if (s.get("filament") or {}).get("id") == filament_id), None)
        if f is None:
            raise LookupError(f"filament {filament_id} not found, or all its spools are archived")
        body: dict = {}
        before: dict = {}
        if "color" in values:
            if f.get("multi_color_hexes"):
                raise ValueError("this filament has several colors, so a single measured one can't replace them")
            old = (f.get("color_hex") or "").lstrip("#").upper()
            # The sensor can't tell how see-through a color is set to be: keep that.
            body["color_hex"] = (color + old[6:] if len(color) == 6 and len(old) == 8 else color) or None
            before["color"] = old or None
        if "td" in values:
            await self.spoolman.ensure_filament_fields(FIELDS, 80)
            kind = await self.spoolman.filament_field_type(TD_KEY)
            date = values["measured"] if "measured" in values else time.strftime("%Y-%m-%d")
            text = f"{td:g}" if td is not None else None
            body["extra"] = {TD_KEY: None if td is None else json.dumps(text if kind == "text" else td),
                             DATE_KEY: json.dumps(date) if date else None}
            before |= {"td": _td(f), "measured": extra_value(f, DATE_KEY)}
        await self.spoolman.patch_filament(filament_id, body)
        return before
