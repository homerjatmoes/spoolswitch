"""Watcher module (was active_spool_watcher.py v2).

Reads which slot each printer is feeding from, maps it to a spool through the slot
assignments (Spoolman Location -> slot, config fallback) and POSTs that spool id to the
printer's own Moonraker Spoolman component.  Usage accounting stays with Moonraker.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

import httpx

from .config import Printer
from .slots import Assignments, SlotMap, build_assignments
from .spoolman import Spoolman

log = logging.getLogger("spoolswitch.watcher")
# The filament sensor at the toolhead, as the makers' own configs name it.
SENSOR = {"qidi": "filament_switch_sensor filament_switch_sensor", "creality": "filament_switch_sensor filament_sensor"}


@dataclass
class PrinterStatus:
    reachable: bool = False
    spoolman_connected: bool = False
    active_index: int | None = None
    spool_id: int | None = None  # spool last posted to Moonraker
    note: str = ""


@dataclass
class Watcher:
    printers: list[Printer]
    slotmap: SlotMap
    spoolman: Spoolman
    http: httpx.AsyncClient
    poll_seconds: float = 30.0
    status: dict[str, PrinterStatus] = field(default_factory=dict)
    _last_posted: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    _warned: set = field(default_factory=set)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _jobs: dict[str, dict] = field(default_factory=dict)        # the print each printer is on, and whether its box fed it
    _held: dict[str, int | None] = field(default_factory=dict)  # "Use now": the box slot the printer reported back then

    def __post_init__(self) -> None:
        for p in self.printers:
            self.status[p.name] = PrinterStatus()

    # ---- printer queries ----------------------------------------------------------
    async def active_slot(self, p: Printer, external: bool = False) -> int | None:
        """0-based index of the slot currently feeding, or None. `external`: there is a spool in the external holder.

        No printer says plainly that it feeds from there: a QIDI gives the same "slot16" when nothing is loaded. So it's
        the external holder when a print runs, the toolhead's sensor sees filament, and no box slot has fed this print."""
        obj = "box_extras" if p.type == "qidi" else "box"
        r = await self.http.get(f"{p.base_url}/printer/objects/query", params={obj: "", SENSOR[p.type]: "", "print_stats": ""})
        r.raise_for_status()
        status = r.json()["result"]["status"]
        if p.type == "qidi":
            idx = parse_qidi_slot((status.get("box_extras") or {}).get("loaded_slot"), p.slots)
        else:
            idx = parse_creality_slot(status.get("box") or {}, p.slots)
        boxed = self._box_fed(p, status.get("print_stats") or {}, idx)
        if not external:
            self._held.pop(p.name, None)
            return idx
        if p.name in self._held:
            if idx is None or idx == self._held[p.name]:
                self._held[p.name] = idx
                return p.slots
            del self._held[p.name]                  # a box slot was loaded since
        if idx is None and boxed is False and (status.get(SENSOR[p.type]) or {}).get("filament_detected"):
            return p.slots
        return idx

    def _box_fed(self, p: Printer, stats: dict, idx: int | None) -> bool | None:
        """Whether a box slot has fed the running print so far; None when nothing prints."""
        if stats.get("state") not in ("printing", "paused"):
            self._jobs.pop(p.name, None)
            return None
        job, took = self._jobs.get(p.name), float(stats.get("total_duration") or 0)
        if not job or job["file"] != stats.get("filename") or took < job["took"]:
            job = self._jobs[p.name] = {"file": stats.get("filename"), "boxed": False}
        job["took"] = took
        job["boxed"] = job["boxed"] or idx is not None
        return job["boxed"]

    async def use_external(self, p: Printer) -> PrinterStatus:
        """The person says the printer feeds from the external holder. Holds until the printer loads a box slot."""
        async with self._lock:
            st = self.status[p.name]
            try:
                assignments = build_assignments(await self.spoolman.spools(), self.slotmap)
                if (p.name, p.slots) not in assignments.mapping:
                    st.note = "put a spool in the external holder first"
                    return st
                self._held.pop(p.name, None)
                self._held[p.name] = await self.active_slot(p)
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                st.note = f"{type(exc).__name__}: {exc}"[:200]
                return st
            self._last_posted.pop(p.name, None)
            return await self.sync_printer(p, assignments)

    async def spoolman_connected(self, p: Printer) -> bool:
        r = await self.http.get(f"{p.base_url}/server/spoolman/status")
        r.raise_for_status()
        return bool(r.json()["result"].get("spoolman_connected"))

    async def post_spool(self, p: Printer, spool_id: int) -> None:
        r = await self.http.post(f"{p.base_url}/server/spoolman/spool_id", json={"spool_id": spool_id})
        r.raise_for_status()

    # ---- sync -----------------------------------------------------------------------
    async def sync_printer(self, p: Printer, assignments: Assignments | None = None) -> PrinterStatus:
        st = self.status[p.name]
        try:
            if assignments is None:
                assignments = build_assignments(await self.spoolman.spools(), self.slotmap)
            st.spoolman_connected = await self.spoolman_connected(p)
            st.reachable = True
            if not st.spoolman_connected:
                st.note = "Moonraker's Spoolman is not connected; skipped"
                return st
            idx = await self.active_slot(p, (p.name, p.slots) in assignments.mapping)
            st.active_index = idx
            if idx is None:
                st.note = "no active slot"
                self._last_posted.pop(p.name, None)     # the next one loaded is posted, also if it is the same again
                return st
            slot = (p.name, idx)
            if slot in assignments.conflicts:
                key = (p.name, idx, tuple(assignments.conflicts[slot]))
                if key not in self._warned:
                    self._warned.add(key)
                    log.warning("%s slot %s: spools %s all claim it; none used",
                                p.name, p.labels()[idx], assignments.conflicts[slot])
                st.note = "several spools claim the active slot"
                return st
            spool_id = assignments.mapping.get(slot)
            if spool_id is None:
                st.note = f"active slot {p.labels()[idx]} has no spool"
                return st  # leave whatever Moonraker has set
            st.note = ""
            if self._last_posted.get(p.name) == (idx, spool_id):
                st.spool_id = spool_id
                return st
            await self.post_spool(p, spool_id)
            self._last_posted[p.name] = (idx, spool_id)
            st.spool_id = spool_id
            log.info("%s: slot %s -> spool %s posted", p.name, p.labels()[idx], spool_id)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            st.reachable = False if isinstance(exc, httpx.TransportError) else st.reachable
            st.note = f"{type(exc).__name__}: {exc}"[:200]
            log.debug("%s: %s", p.name, st.note)  # transient failures retry silently
        return st

    async def tick(self) -> None:
        async with self._lock:
            try:
                assignments = build_assignments(await self.spoolman.spools(), self.slotmap)
            except httpx.HTTPError as exc:
                log.warning("Spoolman unreachable: %s", exc)
                return
            await asyncio.gather(*(self.sync_printer(p, assignments) for p in self.printers))

    async def run(self) -> None:
        log.info("watcher started: %d printers, every %ss", len(self.printers), self.poll_seconds)
        while True:
            await self.tick()
            await asyncio.sleep(self.poll_seconds)


def parse_qidi_slot(val, slots: int) -> int | None:
    """box_extras.loaded_slot: 'slot0'..'slot3' (or a bare int), 0-based. Empty = none."""
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, int):
        idx = val
    else:
        m = re.search(r"-?\d+", str(val))
        if not m:
            return None
        idx = int(m.group())
    return idx if 0 <= idx < slots else None


def parse_creality_slot(box: dict, slots: int) -> int | None:
    """box.T<n>.filament holds a letter A-D while a slot feeds and 'None' when idle."""
    for key, val in sorted(box.items()):
        if re.fullmatch(r"T\d+", key) and isinstance(val, dict):
            f = str(val.get("filament", "")).strip().upper()
            if len(f) == 1 and "A" <= f <= "H" and ord(f) - 65 < slots:
                return ord(f) - 65
    return None
