"""Minimal async Spoolman client."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

log = logging.getLogger("spoolswitch.spoolman")


def spool_label(s: dict) -> str:
    f = s.get("filament") or {}
    vendor = (f.get("vendor") or {}).get("name") or ""
    parts = [vendor, f.get("material") or "", f.get("name") or ""]
    out: list[str] = []
    for p in parts:
        p = p.strip()
        if p and p.lower() not in " ".join(out).lower():
            out.append(p)
    return " ".join(out) or f"Spool {s.get('id')}"


def spool_colors(s: dict) -> list[str]:
    """Every color of a spool's filament as #RRGGBB, or #RRGGBBAA where it's see-through (00 is clear): several for a dual-color, gradient or rainbow one."""
    f = s.get("filament") or {}
    hexes = [h.strip().lstrip("#") for h in (f.get("multi_color_hexes") or "").split(",") if h.strip()]
    if not hexes and f.get("color_hex"):
        hexes = [f["color_hex"].lstrip("#")]
    return [f"#{_plain(h)}" for h in hexes]


def _plain(h: str) -> str:
    """RRGGBB, or RRGGBBAA for a see-through color: an alpha of FF says nothing."""
    h = h.upper()
    return h[:6] if len(h) == 8 and h.endswith("FF") else h


def color_direction(s: dict) -> str | None:
    """How several colors lie: "coaxial" side by side along the strand, "longitudinal" one after another (a gradient).
    None for a single color, or where Spoolman doesn't say."""
    if len(spool_colors(s)) < 2:
        return None
    return (s.get("filament") or {}).get("multi_color_direction") or None


def summarize(s: dict) -> dict:
    colors = spool_colors(s)
    return {
        "id": s["id"],
        "label": spool_label(s),
        "color": colors[0] if colors else "",
        "colors": colors,
        "color_direction": color_direction(s),
        "remaining": round(s["remaining_weight"]) if s.get("remaining_weight") is not None else None,
        "location": s.get("location") or "",
    }


def extra_value(spool: dict, key: str) -> str | None:
    """Spoolman stores extra-field values as JSON-encoded strings."""
    raw = (spool.get("extra") or {}).get(key)
    if raw is None:
        return None
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        val = raw
    return None if val in (None, "") else str(val)


class Spoolman:
    def __init__(self, http: httpx.AsyncClient, base_url: str) -> None:
        self.http = http
        self.api = base_url.rstrip("/") + "/api/v1"

    async def spools(self) -> list[dict]:
        r = await self.http.get(f"{self.api}/spool", params={"allow_archived": "false"})
        r.raise_for_status()
        return r.json()

    async def archived_spools(self) -> list[dict]:
        r = await self.http.get(f"{self.api}/spool", params={"allow_archived": "true"})
        r.raise_for_status()
        return [s for s in r.json() if s.get("archived")]

    async def patch(self, spool_id: int, body: dict[str, Any]) -> dict:
        r = await self.http.patch(f"{self.api}/spool/{spool_id}", json=body)
        r.raise_for_status()
        return r.json()

    async def delete(self, spool_id: int) -> None:
        """Removes the spool for good. One that's already gone is fine."""
        r = await self.http.delete(f"{self.api}/spool/{spool_id}")
        if r.status_code != 404:
            r.raise_for_status()

    async def set_location(self, spool_id: int, location: str) -> dict:
        return await self.patch(spool_id, {"location": location})

    async def ensure_text_field(self, key: str, name: str) -> None:
        """Register a spool extra field. Already existing is fine."""
        r = await self.http.post(
            f"{self.api}/field/spool/{key}", json={"name": name, "field_type": "text", "order": 0}
        )
        if r.status_code >= 400 and r.status_code != 409:
            # Spoolman answers 409 or 400 when the key already exists; check by listing.
            lst = await self.http.get(f"{self.api}/field/spool")
            if lst.status_code == 200 and any(f.get("key") == key for f in lst.json()):
                return
            r.raise_for_status()

    async def set_extra_text(self, spool_id: int, key: str, value: str) -> dict:
        return await self.patch(spool_id, {"extra": {key: json.dumps(value)}})


    async def patch_filament(self, filament_id: int, body: dict[str, Any]) -> dict:
        r = await self.http.patch(f"{self.api}/filament/{filament_id}", json=body)
        r.raise_for_status()
        return r.json()

    async def ensure_range_field(self, key: str, name: str, unit: str, order: int) -> None:
        """Register a filament extra field that holds a whole-number range. One that already exists is left alone."""
        lst = await self.http.get(f"{self.api}/field/filament")
        lst.raise_for_status()
        if any(f.get("key") == key for f in lst.json()):
            return
        r = await self.http.post(f"{self.api}/field/filament/{key}",
                                 json={"name": name, "field_type": "integer_range", "unit": unit, "order": order})
        r.raise_for_status()

    async def ensure_filament_fields(self, fields: list[tuple[str, str, str, str | None]], order: int) -> None:
        """Register filament extra fields (key, name, type, unit). Ones that already exist are left alone."""
        lst = await self.http.get(f"{self.api}/field/filament")
        lst.raise_for_status()
        there = {f.get("key") for f in lst.json()}
        for n, (key, name, ftype, unit) in enumerate(fields):
            if key not in there:
                body = {"name": name, "field_type": ftype, "order": order + n, **({"unit": unit} if unit else {})}
                (await self.http.post(f"{self.api}/field/filament/{key}", json=body)).raise_for_status()

    async def filament_field_type(self, key: str) -> str | None:
        r = await self.http.get(f"{self.api}/field/filament")
        r.raise_for_status()
        return next((f.get("field_type") for f in r.json() if f.get("key") == key), None)


# ---- creating spools (used by 3DFP sync) ---------------------------------------------
DENSITY = {"PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21, "PC": 1.20,
           "PA": 1.14, "NYLON": 1.14, "PVA": 1.23, "HIPS": 1.04, "PP": 0.90}


def density_for(material: str | None) -> float:
    m = (material or "").upper()
    for k, v in DENSITY.items():
        if m.startswith(k):
            return v
    return 1.24


async def _list(sm: "Spoolman", what: str) -> list[dict]:
    r = await sm.http.get(f"{sm.api}/{what}")
    r.raise_for_status()
    return r.json()


async def find_or_create_vendor(sm: "Spoolman", name: str) -> int:
    for v in await _list(sm, "vendor"):
        if (v.get("name") or "").strip().lower() == name.strip().lower():
            return v["id"]
    r = await sm.http.post(f"{sm.api}/vendor", json={"name": name.strip()})
    r.raise_for_status()
    return r.json()["id"]


def parse_colors(value: str | list | None) -> list[str]:
    """The colors 3DFP gives a filament, as RRGGBB (RRGGBBAA if see-through): one, or several for a dual-color, gradient or rainbow one. What
    isn't a color is left out, as Spoolman refuses the whole filament over it."""
    text = ",".join(str(v) for v in value) if isinstance(value, (list, tuple)) else (value or "")
    found = []
    for part in re.split(r"[,;/|\s]+", text):
        h = part.strip().lstrip("#").upper()
        if re.fullmatch(r"[0-9A-F]{3}", h):
            h = "".join(c * 2 for c in h)
        if re.fullmatch(r"[0-9A-F]{6}([0-9A-F]{2})?", h) and _plain(h) not in found:
            found.append(_plain(h))
    return found


_BLENDS = re.compile(r"rainbow|gradient|transition|colou?r[- ]?(change|changing|shift)", re.I)
def blend_direction(name: str) -> str:
    """Spoolman's word for how several colors lie, told from the name: one after another, or side by side."""
    return "longitudinal" if _BLENDS.search(name) else "coaxial"


NAME_MAX = 64  # Spoolman's limit for names and materials


def error_text(exc: Exception) -> str:
    """An HTTP error with what the server said is wrong, not only its status."""
    res = getattr(exc, "response", None)
    if res is None:
        return str(exc)
    try:
        body = res.json()
        detail = body.get("detail") or body.get("message") if isinstance(body, dict) else body
        if isinstance(detail, list):
            detail = "; ".join(f"{'.'.join(str(x) for x in d.get('loc', []) if x != 'body')}: {d.get('msg')} "
                               f"(sent {d.get('input')!r})" for d in detail if isinstance(d, dict))
    except ValueError:
        detail = res.text
    return f"HTTP {res.status_code} from {res.request.url.path}: {str(detail)[:400]}"


async def find_or_create_filament(sm: "Spoolman", vendor_id: int, name: str, material: str,
                                  color_hex: str | list | None, weight: float = 1000.0) -> tuple[dict, bool]:
    """The filament, and whether it had to be made."""
    colors = parse_colors(color_hex)
    hexv = colors[0] if len(colors) == 1 else None
    name, material = (name or "").strip()[:NAME_MAX].strip(), (material or "").strip()[:NAME_MAX]
    for f in await _list(sm, "filament"):
        if ((f.get("vendor") or {}).get("id") == vendor_id
                and (f.get("material") or "").lower() == material.lower()
                and (f.get("name") or "").lower() == name.lower()
                # A multicolor filament has no color_hex, and may have been given its colors by hand: its name tells it.
                # So does one 3DFP gives no color for. Its opacity may have been set by hand too, so that isn't compared.
                and (f.get("multi_color_hexes") or not colors
                     or (f.get("color_hex") or "").lstrip("#").upper()[:6] == (hexv or "")[:6])):
            return f, False
    body = {"name": name, "vendor_id": vendor_id, "material": material or "Unknown",
            "density": density_for(material), "diameter": 1.75, "weight": weight}
    if hexv:
        body["color_hex"] = hexv
    elif colors:
        body["multi_color_hexes"] = ",".join(colors)
        body["multi_color_direction"] = blend_direction(name)
    r = await sm.http.post(f"{sm.api}/filament", json=body)
    r.raise_for_status()
    return r.json(), True


async def create_spool(sm: "Spoolman", filament: dict, remaining: float | None, location: str,
                       extra: dict[str, str]) -> dict:
    body: dict = {"filament_id": filament["id"], "location": location,
                  "extra": {k: json.dumps(v) for k, v in extra.items()}}
    if remaining is not None:
        body["remaining_weight"] = float(remaining)
        if filament.get("weight") and remaining > filament["weight"]:      # Spoolman holds no more than a full spool
            body["initial_weight"] = float(remaining)
    r = await sm.http.post(f"{sm.api}/spool", json=body)
    r.raise_for_status()
    return r.json()


def lacks_price(s: dict) -> bool:
    """Neither the spool nor its filament has a price. 0 counts as one."""
    return s.get("price") is None and (s.get("filament") or {}).get("price") is None


async def archive_spool(sm: "Spoolman", spool_id: int) -> None:
    await sm.patch(spool_id, {"archived": True})
