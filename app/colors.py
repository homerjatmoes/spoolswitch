"""Missing colors of multicolor filaments, looked up on 3D Filament Profiles (3DFP).

A filament whose name says it has several colors (dual, rainbow, gradient...) but that has fewer than two in Spoolman gets
them from the 3DFP spool linked to it, or else from its own 3DFP number. Looking up and writing are separate steps.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import httpx

from .spoolman import Spoolman, blend_direction, error_text, extra_value, parse_colors, spool_colors, spool_label
from .sync import Sync
from .tdfp import TdfpError

log = logging.getLogger("spoolswitch.colors")
SEVERAL = re.compile(r"\b(dual|duo|bi-?colou?r|two-?tone|tri-?colou?r|tri|triple|quad|multi-?colou?r(?:ed)?|co-?extru\w*|rainbow|gradient"
                     r"|transition|colou?r[- ]?(?:change|changing|shift))\b", re.I)
CACHE = "filament_colors"
PAUSE = 1.1      # seconds between lookups: 3DFP allows 60 requests a minute


class Colors:
    def __init__(self, spoolman: Spoolman, sync: Sync, data_dir: Path, pause: float = PAUSE) -> None:
        self.spoolman, self.sync, self.data_dir, self.pause = spoolman, sync, data_dir, pause
        self.task: asyncio.Task | None = None
        self.done = self.total = 0
        self.error = ""
        self._writing = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def _missing(self) -> list[dict]:
        spools = await self.spoolman.spools()
        codes = {s["id"]: code for code, s in self.sync.links(spools).items()}
        found: dict[int, dict] = {}
        for s in spools:
            f = s.get("filament") or {}
            text = f"{f.get('material') or ''} {f.get('name') or ''}"
            if f.get("id") is None or len(spool_colors(s)) > 1 or not SEVERAL.search(text):
                continue
            item = found.setdefault(f["id"], {"id": f["id"], "label": spool_label(s), "filament": f, "colors": [],
                                              "own": str(extra_value(f, "spooldb_filament_id") or "").strip(), "numbers": set()})
            t = self.sync.db.cache_get(codes[s["id"]]) if s["id"] in codes else None
            if t:
                colors = parse_colors(t.get("rgb"))
                item["colors"] = item["colors"] or (colors if len(colors) > 1 else [])
                if t.get("filament_id"):
                    item["numbers"].add(str(t["filament_id"]))
        for i in found.values():
            i["number"] = i["own"] if i["own"].isdigit() else next(iter(i["numbers"])) if len(i["numbers"]) == 1 else None
        return sorted(found.values(), key=lambda i: i["label"].lower())

    async def status(self) -> dict:
        cache = self.sync.db.get(CACHE) or {}
        fill, left, todo = [], [], set()
        for i in await self._missing():
            colors = i["colors"] or cache.get(i["number"] or "") or []
            if len(colors) > 1:
                fill.append({"id": i["id"], "label": i["label"], "colors": [f"#{c}" for c in colors]})
            elif i["number"] and i["number"] not in cache:
                todo.add(i["number"])
            else:
                left.append({"id": i["id"], "label": i["label"],
                             "why": "3DFP has fewer than two colors" if i["number"] else "not linked to 3DFP"})
        return {"enabled": self.sync.enabled, "running": self.running, "done": self.done, "total": self.total,
                "error": self.error, "to_look_up": len(todo), "fill": fill, "left": left}

    async def look_up(self) -> None:
        if self.running:
            return
        cache = self.sync.db.get(CACHE) or {}
        todo = sorted({i["number"] for i in await self._missing() if i["number"] and not i["colors"]} - set(cache), key=int)
        if self.running:       # started by another request meanwhile
            return
        self.done, self.total, self.error = 0, len(todo), ""
        self.task = asyncio.create_task(self._run(todo, cache))

    async def _run(self, todo: list[str], cache: dict) -> None:
        for n in todo:
            try:
                d = await self.sync.tdfp.filament(n)
            except (TdfpError, httpx.HTTPError) as exc:
                self.error = f"stopped after {self.done} of {self.total}: {exc}"
                log.warning("color lookup %s", self.error)
                return
            cache[n] = parse_colors((d or {}).get("rgb") or (d or {}).get("colors"))
            self.sync.db.set(CACHE, cache)         # kept as it goes, so stopping loses nothing
            self.done += 1
            if self.done < self.total:
                await asyncio.sleep(self.pause)

    async def write(self) -> dict:
        async with self._writing:
            fill = (await self.status())["fill"]
            if not fill:
                return {"written": 0, "errors": []}
            before = {i["id"]: i["filament"] for i in await self._missing()}
            folder = self.data_dir / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / time.strftime("filaments-colors-%Y%m%d-%H%M%S.json")
            backup.write_text(json.dumps([before[i["id"]] for i in fill if i["id"] in before], indent=1))
            written, errors = 0, []
            for i in fill:
                name = (before.get(i["id"]) or {}).get("name") or i["label"]
                body = {"color_hex": None, "multi_color_hexes": ",".join(c.lstrip("#") for c in i["colors"]),
                        "multi_color_direction": blend_direction(name)}
                try:
                    await self.spoolman.patch_filament(i["id"], body)
                    written += 1
                except httpx.HTTPError as exc:
                    errors.append(f"{i['label']}: {error_text(exc)}")
            log.info("colors written to %d filaments; backup %s", written, backup)
            return {"written": written, "errors": errors, "backup": backup.name}
