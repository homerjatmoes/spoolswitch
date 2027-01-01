"""Nozzle and bed temperatures for the filaments in Spoolman, looked up on 3D Filament Profiles (3DFP).

Each filament is looked up by its own 3DFP number, never by name: from the `spooldb_filament_id` field the CSV import
left on it, else from the 3DFP spool linked to one of its spools. The ranges go in two filament fields, nozzle_temp and
bed_temp. Looking up and writing are separate steps, and a value that is already there is never changed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import httpx

from .spoolman import Spoolman, error_text, extra_value, spool_label
from .sync import Sync
from .tdfp import TdfpError

log = logging.getLogger("spoolswitch.temps")
FIELDS = {"nozzle_temp": ("Nozzle temp", "temp_min", "temp_max"),
          "bed_temp": ("Bed temp", "bed_temp_min", "bed_temp_max")}
SETTINGS = {"nozzle_temp": "settings_extruder_temp", "bed_temp": "settings_bed_temp"}   # Spoolman's own single values
CACHE = "filament_temps"
PAUSE = 1.1      # seconds between lookups: 3DFP allows 60 requests a minute


def temp_range(d: dict, lo: str, hi: str) -> list[int] | None:
    a, b = d.get(lo) or None, d.get(hi) or None      # 0 means not filled in
    if a is None and b is None:
        return None
    a, b = a or b, b or a
    return sorted([round(float(a)), round(float(b))])


class Temps:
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
        """Filaments in use that lack a temperature, with their 3DFP number if it's known."""
        spools = await self.spoolman.spools()
        codes = {s["id"]: code for code, s in self.sync.links(spools).items()}
        found: dict[int, dict] = {}
        for s in spools:
            f = s.get("filament") or {}
            if not f.get("id"):
                continue
            lacks = [k for k in FIELDS if not extra_value(f, k) and not f.get(SETTINGS[k])]
            if not lacks:
                continue
            item = found.setdefault(f["id"], {"id": f["id"], "spool": s["id"], "label": spool_label(s), "lacks": lacks, "filament": f,
                                              "own": extra_value(f, "spooldb_filament_id"), "linked": set()})
            item["spool"] = max(item["spool"], s["id"])          # the newest one is the one to edit
            t = self.sync.db.cache_get(codes[s["id"]]) if s["id"] in codes else None
            if t and t.get("filament_id"):
                item["linked"].add(str(t["filament_id"]))
        for item in found.values():
            own, linked = str(item["own"] or "").strip(), item["linked"]
            item["number"] = own if own.isdigit() else next(iter(linked)) if len(linked) == 1 else None
            item["why"] = "" if item["number"] else \
                "its spools link to different 3DFP filaments" if linked else "not linked to 3DFP"
        return sorted(found.values(), key=lambda i: i["label"].lower())

    async def status(self) -> dict:
        cache = self.sync.db.get(CACHE) or {}
        fill, left, todo, missing = [], [], set(), await self._missing()
        for i in missing:
            n = i["number"]
            if not n:
                left.append({"id": i["id"], "label": i["label"], "why": i["why"]})
            elif n not in cache:
                todo.add(n)
            else:
                new = {k: cache[n][k] for k in i["lacks"] if (cache[n] or {}).get(k)}
                if new:
                    fill.append({"id": i["id"], "label": i["label"], "new": new})
                if len(new) < len(i["lacks"]):
                    gone = [FIELDS[k][0].lower() for k in i["lacks"] if k not in new]
                    left.append({"id": i["id"], "label": i["label"], "why": "3DFP has no " + " or ".join(gone)
                                 if cache[n] else "not found on 3DFP"})
        return {"enabled": self.sync.enabled, "running": self.running, "done": self.done, "total": self.total,
                "error": self.error, "to_look_up": len(todo), "fill": fill, "left": left,
                "missing": [{"id": i["id"], "label": i["label"], "spool": i["spool"],
                             "lacks": [FIELDS[k][0].split()[0].lower() for k in i["lacks"]]} for i in missing]}

    async def set_by_hand(self, filament_id: int, new: dict[str, list[int] | None]) -> None:
        """Ranges typed on the Spools page, over what was there. None empties one."""
        for n, (key, (name, *_)) in enumerate(FIELDS.items()):
            if key in new:
                await self.spoolman.ensure_range_field(key, name, "°C", 50 + n)
        await self.spoolman.patch_filament(filament_id, {"extra": {k: json.dumps(v) if v else None for k, v in new.items()}})

    async def look_up(self) -> None:
        """Ask 3DFP about the filaments it hasn't been asked about, in the background: a minute per 55 or so."""
        if self.running:
            return
        cache = self.sync.db.get(CACHE) or {}
        todo = sorted({i["number"] for i in await self._missing() if i["number"]} - set(cache), key=int)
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
                log.warning("temperature lookup %s", self.error)
                return
            cache[n] = {k: temp_range(d, lo, hi) for k, (_, lo, hi) in FIELDS.items()} if d else None
            self.sync.db.set(CACHE, cache)         # kept as it goes, so stopping loses nothing
            self.done += 1
            if self.done < self.total:
                await asyncio.sleep(self.pause)

    async def fill_imported(self, fil: dict, made: bool, number: object) -> dict:
        """A spool just came in from 3DFP: give its filament the temperatures 3DFP has, and if the filament is new, its
        spool size too. One request, or none when nothing is missing. The import goes on without them if 3DFP fails."""
        lacks = [k for k in FIELDS if not extra_value(fil, k) and not fil.get(SETTINGS[k])]
        n, cache = str(number or ""), self.sync.db.get(CACHE) or {}
        if not n.isdigit() or not (made or lacks):
            return fil
        try:
            body: dict = {}
            if made or n not in cache:
                d = await self.sync.tdfp.filament(n)
                cache[n] = {k: temp_range(d, lo, hi) for k, (_, lo, hi) in FIELDS.items()} if d else None
                self.sync.db.set(CACHE, cache)
                for key, src in (("weight", "nominal_weight"), ("spool_weight", "spool_weight")):
                    if made and d and float(d.get(src) or 0) > 0:
                        body[key] = float(d[src])
            new = {k: cache[n][k] for k in lacks if (cache[n] or {}).get(k)}
            if new:
                for i, (key, (name, *_)) in enumerate(FIELDS.items()):
                    await self.spoolman.ensure_range_field(key, name, "°C", 50 + i)
                body["extra"] = {k: json.dumps(v) for k, v in new.items()}
            return {**fil, **await self.spoolman.patch_filament(fil["id"], body)} if body else fil
        except (TdfpError, httpx.HTTPError, TypeError, ValueError) as exc:
            self.sync.note("warning", f"temperatures of 3DFP filament {n} not filled in: "
                                      f"{error_text(exc) if isinstance(exc, httpx.HTTPError) else exc}")
            return fil

    async def write(self) -> dict:
        async with self._writing:
            fill = (await self.status())["fill"]
            if not fill:
                return {"written": 0, "errors": []}
            before = {i["id"]: i["filament"] for i in await self._missing()}
            folder = self.data_dir / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / time.strftime("filaments-%Y%m%d-%H%M%S.json")
            backup.write_text(json.dumps([before[i["id"]] for i in fill if i["id"] in before], indent=1))
            for n, (key, (name, *_)) in enumerate(FIELDS.items()):
                await self.spoolman.ensure_range_field(key, name, "°C", 50 + n)
            written, errors = 0, []
            for i in fill:
                try:
                    await self.spoolman.patch_filament(i["id"], {"extra": {k: json.dumps(v) for k, v in i["new"].items()}})
                    written += 1
                except httpx.HTTPError as exc:
                    errors.append(f"{i['label']}: {error_text(exc)}")
            log.info("temperatures written to %d filaments; backup %s", written, backup)
            return {"written": written, "errors": errors, "backup": backup.name}
