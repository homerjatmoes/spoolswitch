"""3D Filament Profiles (3DFP) API client.

Docs: https://3dfilamentprofiles.com/docs/api
- Auth: Authorization: Bearer 3dfp_...
- GET /my/spools[?updated_since=ISO]  -> {data: [...], deleted: [...], as_of}
- GET /my/spools/{short_code}
- GET /filaments/{id}  -> temperatures and other details of one filament
- PATCH /my/spools  (array of <=50 updates, applied in order; per-item errors; counts as one request)
- DELETE /my/spools/{short_code}
- 60 req/min per key, monthly quota; 400/404/422 count, 401/402 don't.
"""
from __future__ import annotations

import asyncio
import json
import time
import logging
from typing import Any

import httpx

log = logging.getLogger("spoolswitch.tdfp")
BASE = "https://3dfilamentprofiles.com/api/v1"
MAX_PAGES = 40
BULK_MAX = 50


class TdfpError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"3DFP {status} {code}: {message}".strip())
        self.status, self.code = status, code


class Tdfp:
    def __init__(self, http: httpx.AsyncClient, key: str, base: str = BASE) -> None:
        self.http, self.key, self.base = http, key, base.rstrip("/")
        self.requests = 0
        # Monthly quota as 3DFP reports it on every authenticated reply (X-RateLimit-Limit/-Remaining).
        self.quota: dict | None = None          # {"limit", "remaining", "at"}
        self.on_quota = None                    # called with self.quota when it changes

    @property
    def enabled(self) -> bool:
        return bool(self.key)

    def _note_quota(self, r) -> None:
        lim, rem = r.headers.get("X-RateLimit-Limit"), r.headers.get("X-RateLimit-Remaining")
        if r.status_code == 429 or lim is None or rem is None:   # a per-minute 429 says nothing about the month
            return
        try:
            q = {"limit": int(lim), "remaining": int(rem), "at": time.time()}
        except ValueError:
            return
        changed = not self.quota or (self.quota["limit"], self.quota["remaining"]) != (q["limit"], q["remaining"])
        self.quota = q
        if changed and self.on_quota:
            self.on_quota(q)

    async def _req(self, method: str, path: str, **kw) -> Any:
        if not self.key:
            raise TdfpError(0, "no_key", "TDFP_API_KEY is not set")
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json"}
        for attempt in range(3):
            r = await self.http.request(method, self.base + path, headers=headers, timeout=30, **kw)
            self.requests += 1
            self._note_quota(r)
            if r.status_code == 429 and attempt < 2:
                wait = min(float(r.headers.get("Retry-After", "5") or 5), 60)
                log.warning("3DFP rate limited; waiting %ss", wait)
                await asyncio.sleep(wait)
                continue
            break
        if r.status_code == 204:
            return None
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400:
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                code, msg = err.get("code", ""), err.get("message", "")
            else:
                code, msg = (err or body.get("code") or "error") if isinstance(body, dict) else "error", \
                    (body.get("message", "") if isinstance(body, dict) else "")
            raise TdfpError(r.status_code, str(code), str(msg))
        return body

    async def spools(self, updated_since: str | None = None) -> dict:
        params = {"updated_since": updated_since} if updated_since else {}
        body = await self._req("GET", "/my/spools", params=params or None)
        data = list(body.get("data") or [])
        # The docs give list endpoints `page`/`total`. /my/spools has returned everything in one reply so far;
        # if it ever pages, fetch the rest rather than silently seeing only the first page.
        total, page = body.get("total"), 1
        while isinstance(total, int) and len(data) < total and page < MAX_PAGES:
            page += 1
            more = await self._req("GET", "/my/spools", params={**params, "page": page})
            got = more.get("data") or []
            if not got:
                break
            data += got
        return {"data": data, "deleted": body.get("deleted") or [], "as_of": body.get("as_of")}

    async def spool(self, code: str) -> dict | None:
        try:
            body = await self._req("GET", f"/my/spools/{code}")
        except TdfpError as exc:
            if exc.status == 404:
                return None
            raise
        return body.get("data", body) if isinstance(body, dict) else None

    async def delete(self, code: str) -> None:
        """Removes the spool from 3DFP for good. One that's already gone is fine."""
        try:
            await self._req("DELETE", f"/my/spools/{code}")
        except TdfpError as exc:
            if exc.status != 404:
                raise

    async def filament(self, number: str | int) -> dict | None:
        """One filament of 3DFP's database, with its temperatures. None if it isn't there."""
        try:
            body = await self._req("GET", f"/filaments/{number}")
        except TdfpError as exc:
            if exc.status == 404:
                return None
            raise
        return body.get("data", body) if isinstance(body, dict) else None

    async def patch_many(self, updates: list[dict]) -> list[dict]:
        """Bulk update in order, 50 per call. Returns one result per update (may hold 'error')."""
        out: list[dict] = []
        for i in range(0, len(updates), BULK_MAX):
            chunk = updates[i:i + BULK_MAX]
            body = await self._req("PATCH", "/my/spools", json=chunk)
            data = (body or {}).get("data") or []
            for upd, res in zip(chunk, data + [{}] * (len(chunk) - len(data))):
                out.append({"short_code": upd["short_code"], **(res or {})})
        return out


def conflict_occupant(item: dict, known: set[str], own: str) -> str | None:
    """The spool a location_conflict says is already in the slot (3DFP 2.379 returns it with the error). Its exact
    field isn't documented, so take a `short_code` anywhere in the error, else a known spool code in its text."""
    err = item.get("error")
    if not isinstance(err, dict):
        return None
    found: list[str] = []

    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k == "short_code" and isinstance(x, str):
                    found.append(x.upper())
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(err)
    if not found:
        import re
        words = {w.upper() for w in re.findall(r"[A-Za-z0-9]{5,}", json.dumps(err))}
        found = [w for w in words if w in known]
    found = [c for c in found if c != own.upper()]
    return found[0] if len(set(found)) == 1 else None


def error_text(item: dict) -> str | None:
    err = item.get("error")
    if not err:
        return None
    if isinstance(err, dict):
        return f"{err.get('code', 'error')}: {err.get('message', '')}".strip(": ")
    return str(err)
