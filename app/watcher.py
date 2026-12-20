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
from typing import Callable

import httpx

from .config import Printer
from .slots import Assignments, SlotMap, build_assignments
from .spoolman import Spoolman

log = logging.getLogger("spoolswitch.watcher")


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
    on_print_end: Callable[[str], None] | None = None
    _print_state: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        for p in self.printers:
            self.status[p.name] = PrinterStatus()

    # ---- printer queries ----------------------------------------------------------
    async def active_slot(self, p: Printer) -> int | None:
        """0-based index of the slot currently feeding, or None."""
        obj = "box_extras" if p.type == "qidi" else "box"
        r = await self.http.get(f"{p.base_url}/printer/objects/query", params={obj: "", "print_stats": "state"})
        r.raise_for_status()
        status = r.json()["result"]["status"]
        self._track_print(p, (status.get("print_stats") or {}).get("state"))
        if p.type == "qidi":
            return parse_qidi_slot((status.get("box_extras") or {}).get("loaded_slot"), p.slots)
        return parse_creality_slot(status.get("box") or {}, p.slots)

    def _track_print(self, p: Printer, state: str | None) -> None:
        if state is None:
            return
        prev = self._print_state.get(p.name)
        self._print_state[p.name] = state
        if prev in ("printing", "paused") and state not in ("printing", "paused") and self.on_print_end:
            log.info("%s: print ended (%s)", p.name, state)
            self.on_print_end(p.name)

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
            idx = await self.active_slot(p)
            st.active_index = idx
            if idx is None:
                st.note = "no active slot"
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
