"""Slot map: Spoolman Location text <-> (printer, slot index)."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .config import Printer, norm

log = logging.getLogger("spoolswitch.slots")

Slot = tuple[str, int]  # (printer.name, slot index 0-based)


class SlotMap:
    def __init__(self, printers: list[Printer]) -> None:
        self.printers = {p.name: p for p in printers}
        self._lookup: dict[str, Slot] = {}
        for p in printers:
            for idx, label in enumerate(p.labels()):
                labels = {norm(label), str(idx + 1)}
                for name in p.names():
                    for lab in labels:
                        key = norm(name) + lab
                        prev = self._lookup.get(key)
                        if prev and prev != (p.name, idx):
                            log.warning("location text %r matches two slots; keeping %s", key, prev)
                            continue
                        self._lookup[key] = (p.name, idx)

    def resolve(self, text: str | None) -> Slot | None:
        return self._lookup.get(norm(text)) if text else None

    def printer(self, name: str) -> Printer:
        return self.printers[name]

    def all_slots(self) -> list[Slot]:
        return [(p.name, i) for p in self.printers.values() for i in range(p.slots)]


@dataclass
class Assignments:
    mapping: dict[Slot, int]  # slot -> spool id (usable)
    source: dict[Slot, str]  # "location" | "config"
    conflicts: dict[Slot, list[int]]  # slot -> competing spool ids (unusable)


def build_assignments(spools: list[dict], slotmap: SlotMap) -> Assignments:
    claims: dict[Slot, list[int]] = {}
    for s in spools:
        if s.get("archived"):
            continue
        slot = slotmap.resolve(s.get("location"))
        if slot:
            claims.setdefault(slot, []).append(s["id"])
    mapping: dict[Slot, int] = {}
    source: dict[Slot, str] = {}
    conflicts: dict[Slot, list[int]] = {}
    for slot, ids in claims.items():
        if len(ids) == 1:
            mapping[slot] = ids[0]
            source[slot] = "location"
        else:
            conflicts[slot] = sorted(ids)
    known = {s["id"] for s in spools if not s.get("archived")}
    for p in slotmap.printers.values():
        for label, sid in p.fallback.items():
            slot = slotmap.resolve(p.name + " " + label)
            if slot and slot not in mapping and slot not in conflicts and sid in known:
                mapping[slot] = sid
                source[slot] = "config"
    return Assignments(mapping, source, conflicts)


# ---- Scan text parsing -------------------------------------------------------------

_SPOOLMAN_QR = re.compile(r"web\+spoolman:s-(\d+)", re.I)
_SLOT_URL = re.compile(r"/s/([^/?#\s]+)")
_SLOT_URI = re.compile(r"^spoolswitch:slot:(.+)$", re.I)
_TDFP = re.compile(r"/my/spools?/([A-Za-z0-9_-]+)", re.I)


def parse_scan(text: str, slotmap: SlotMap) -> dict:
    """Classify scanned/typed text. Returns {kind: slot|spool|tdfp|unknown, ...}."""
    t = (text or "").strip()
    if not t:
        return {"kind": "unknown", "text": t}
    if m := _SPOOLMAN_QR.search(t):
        return {"kind": "spool", "spool_id": int(m.group(1))}
    for rx in (_SLOT_URI, _SLOT_URL):
        if m := rx.search(t):
            key = m.group(1)
            slot = slotmap.resolve(key)
            if slot:
                return _slot(slotmap, slot)
            return {"kind": "unknown", "text": t, "error": f"unknown slot '{key}'"}
    if m := _TDFP.search(t):
        return {"kind": "tdfp", "code": m.group(1)}
    if slot := slotmap.resolve(t):
        return _slot(slotmap, slot)
    if t.isdigit() and len(t) <= 6:
        return {"kind": "spool", "spool_id": int(t)}
    return {"kind": "unknown", "text": t}


def _slot(slotmap: SlotMap, slot: Slot) -> dict:
    p = slotmap.printer(slot[0])
    return {"kind": "slot", "printer": p.name, "index": slot[1], "key": p.slot_key(slot[1])}
