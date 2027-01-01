"""Switch a spool into a slot (and undo it). History lives in SQLite."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from pathlib import Path

import httpx

from .config import Settings
from .slots import SlotMap, Slot
from .spoolman import Spoolman, spool_label
from .watcher import Watcher

DEFAULT_PARK = "Shelf"


class SwitchError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class History:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, summary TEXT,"
            "changes TEXT, undone INTEGER DEFAULT 0)"
        )
        self.db.commit()

    def add(self, kind: str, summary: str, changes: list[dict]) -> int:
        cur = self.db.execute(
            "INSERT INTO history (ts, kind, summary, changes) VALUES (?,?,?,?)",
            (time.time(), kind, summary, json.dumps(changes)),
        )
        self.db.commit()
        return int(cur.lastrowid)

    def get(self, hid: int) -> dict | None:
        row = self.db.execute(
            "SELECT id, ts, kind, summary, changes, undone FROM history WHERE id=?", (hid,)
        ).fetchone()
        return self._row(row) if row else None

    def recent(self, n: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, ts, kind, summary, changes, undone FROM history ORDER BY id DESC LIMIT ?", (n,)
        ).fetchall()
        return [self._row(r) for r in rows]

    def mark_undone(self, hid: int) -> None:
        self.db.execute("UPDATE history SET undone=1 WHERE id=?", (hid,))
        self.db.commit()

    @staticmethod
    def _row(r) -> dict:
        return {"id": r[0], "ts": r[1], "kind": r[2], "summary": r[3],
                "changes": json.loads(r[4]), "undone": bool(r[5])}


@dataclass
class Switcher:
    settings: Settings
    slotmap: SlotMap
    spoolman: Spoolman
    watcher: Watcher | None
    history: History
    on_moves: Callable[[list[dict]], Awaitable[None]] | None = None

    # ---- helpers ----------------------------------------------------------------
    def _park_for(self, incoming: dict | None) -> str:
        park = self.settings.park_location
        if park.lower() == "previous":
            prev = (incoming or {}).get("location") or ""
            if prev and not self.slotmap.resolve(prev):
                return prev
            return DEFAULT_PARK
        return park

    def _slot(self, text: str) -> Slot:
        slot = self.slotmap.resolve(text)
        if not slot:
            raise SwitchError(f"unknown slot '{text}'", 404)
        return slot

    async def _resync(self, slots: set[Slot]) -> None:
        if not self.watcher:
            return
        for name in {s[0] for s in slots}:
            await self.watcher.sync_printer(self.slotmap.printer(name))

    async def _mirror(self, moves: list[dict]) -> None:
        if self.on_moves and moves:
            try:
                await self.on_moves(moves)
            except Exception:  # 3DFP trouble must never break a switch
                import logging
                logging.getLogger("spoolswitch").exception("mirroring moves failed")

    async def _apply(self, kind: str, summary: str, changes: list[dict], touched: set[Slot]) -> dict:
        hid = self.history.add(kind, summary, changes)
        await self._resync(touched)
        await self._mirror(changes)
        return {"ok": True, "summary": summary, "history_id": hid, "changes": changes}

    # ---- actions ----------------------------------------------------------------
    async def switch(self, slot_text: str, spool_id: int, link_code: str | None = None) -> dict:
        printer_name, idx = slot = self._slot(slot_text)
        printer = self.slotmap.printer(printer_name)
        try:
            spools = await self.spoolman.spools()
        except httpx.HTTPError as exc:
            raise SwitchError(f"Spoolman unreachable: {exc}", 502) from exc
        target = next((s for s in spools if s["id"] == spool_id), None)
        if not target:
            raise SwitchError(f"spool {spool_id} not found (archived?)", 404)
        new_loc = printer.location(idx, self.settings.location_format)
        label = f"{spool_label(target)} (#{spool_id})"

        occupants = [s for s in spools
                     if s["id"] != spool_id and self.slotmap.resolve(s.get("location")) == slot]
        old_slot = self.slotmap.resolve(target.get("location"))
        if old_slot == slot and not occupants:
            return {"ok": True, "noop": True, "summary": f"{label} is already in {new_loc}",
                    "history_id": None, "changes": []}

        changes: list[dict] = []
        try:
            if link_code:
                await self.spoolman.ensure_text_field(self.settings.link_field, "3DFP code")
                await self.spoolman.set_extra_text(spool_id, self.settings.link_field, link_code)
            dest = self._park_for(target)
            for occ in occupants:  # park first so two spools never claim one slot
                await self.spoolman.set_location(occ["id"], dest)
                changes.append({"spool_id": occ["id"], "old": occ.get("location") or "", "new": dest})
            await self.spoolman.set_location(spool_id, new_loc)
            changes.append({"spool_id": spool_id, "old": target.get("location") or "", "new": new_loc})
        except httpx.HTTPError as exc:
            if changes:  # keep what already happened undoable
                self.history.add("switch-partial", f"partial switch to {new_loc}: {exc}", changes)
            raise SwitchError(f"Spoolman update failed: {exc}", 502) from exc

        summary = f"{new_loc} ← {label}"
        if occupants:
            summary += "; " + ", ".join(f"#{o['id']} → {dest}" for o in occupants)
        touched = {slot} | ({old_slot} if old_slot else set())
        return await self._apply("switch", summary, changes, touched)

    async def move(self, spool_id: int, location: str) -> dict:
        """To a shelf or any other place that isn't a printer slot."""
        location = location.strip()
        if not location or len(location) > 64:
            raise SwitchError("a location has 1 to 64 characters")
        if self.slotmap.resolve(location):
            raise SwitchError(f"{location} is a printer slot: pick it under its printer")
        target = next((s for s in await self._active() if s["id"] == spool_id), None)
        if not target:
            raise SwitchError(f"spool {spool_id} not found (archived?)", 404)
        label, old = f"{spool_label(target)} (#{spool_id})", target.get("location") or ""
        if old == location:
            return {"ok": True, "noop": True, "summary": f"{label} is already in {location}", "history_id": None, "changes": []}
        try:
            await self.spoolman.set_location(spool_id, location)
        except httpx.HTTPError as exc:
            raise SwitchError(f"Spoolman update failed: {exc}", 502) from exc
        slot = self.slotmap.resolve(old)
        return await self._apply("move", f"{label} → {location}", [{"spool_id": spool_id, "old": old, "new": location}],
                                 {slot} if slot else set())

    async def _active(self) -> list[dict]:
        try:
            return await self.spoolman.spools()
        except httpx.HTTPError as exc:
            raise SwitchError(f"Spoolman unreachable: {exc}", 502) from exc

    async def set_archived(self, spool_id: int, archived: bool) -> tuple[dict, list[dict]]:
        """Archive or restore. An archived spool can't stay in a slot, and one coming back never takes a slot.
        Returns the spool as it is now, and the other active ones."""
        active = await self._active()
        try:
            pool = active if archived else await self.spoolman.archived_spools()
            s = next((x for x in pool if x["id"] == spool_id), None)
            if not s:
                raise SwitchError(f"no {'active' if archived else 'archived'} spool {spool_id}", 404)
            slot, body = self.slotmap.resolve(s.get("location")), {"archived": archived}
            if slot:
                body["location"] = self._park_for(None)
            s = {**s, **await self.spoolman.patch(spool_id, body)}
        except httpx.HTTPError as exc:
            raise SwitchError(f"Spoolman: {exc}", 502) from exc
        if slot:
            await self._resync({slot})
        return s, [x for x in active if x["id"] != spool_id]

    async def unload(self, slot_text: str) -> dict:
        slot = self._slot(slot_text)
        spools = await self.spoolman.spools()
        occupants = [s for s in spools if self.slotmap.resolve(s.get("location")) == slot]
        if not occupants:
            return {"ok": True, "noop": True, "summary": "slot is already empty",
                    "history_id": None, "changes": []}
        dest = self._park_for(None)
        changes = []
        for occ in occupants:
            await self.spoolman.set_location(occ["id"], dest)
            changes.append({"spool_id": occ["id"], "old": occ.get("location") or "", "new": dest})
        printer = self.slotmap.printer(slot[0])
        summary = f"{printer.location(slot[1], self.settings.location_format)} emptied → {dest}"
        return await self._apply("unload", summary, changes, {slot})

    async def undo(self, history_id: int) -> dict:
        entry = self.history.get(history_id)
        if not entry:
            raise SwitchError("no such history entry", 404)
        if entry["undone"]:
            raise SwitchError("already undone", 409)
        spools = {s["id"]: s for s in await self.spoolman.spools()}
        touched: set[Slot] = set()
        skipped, moves = [], []
        for ch in reversed(entry["changes"]):
            cur = spools.get(ch["spool_id"])
            if cur is None or (cur.get("location") or "") != ch["new"]:
                skipped.append(ch["spool_id"])  # moved again since; don't clobber
                continue
            await self.spoolman.set_location(ch["spool_id"], ch["old"])
            moves.append({"spool_id": ch["spool_id"], "new": ch["old"]})
            for loc in (ch["old"], ch["new"]):
                if s := self.slotmap.resolve(loc):
                    touched.add(s)
        self.history.mark_undone(history_id)
        await self._resync(touched)
        await self._mirror(moves)
        msg = f"undid: {entry['summary']}"
        if skipped:
            msg += f" (left spools {skipped} alone: moved since)"
        return {"ok": True, "summary": msg, "skipped": skipped}
