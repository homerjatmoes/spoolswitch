"""Minimal async Spoolman client."""
from __future__ import annotations

import json
import logging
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


def summarize(s: dict) -> dict:
    f = s.get("filament") or {}
    color = f.get("color_hex") or ""
    return {
        "id": s["id"],
        "label": spool_label(s),
        "color": f"#{color.lstrip('#')}" if color else "",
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

    async def patch(self, spool_id: int, body: dict[str, Any]) -> dict:
        r = await self.http.patch(f"{self.api}/spool/{spool_id}", json=body)
        r.raise_for_status()
        return r.json()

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
