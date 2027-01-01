"""Stage 2: keep Spoolman and 3D Filament Profiles in step.

Link key: Spoolman extra field `tdfp_code` = 3DFP short_code; 3DFP external_id = "spoolman:<id>".
Ownership:
- New spools start in 3DFP; the poll creates them in Spoolman.
- Remaining weight: Spoolman (printer-measured) -> 3DFP as absolute remaining_grams after prints;
  a weight edited in 3DFP (spool weighed) is copied to Spoolman on the next poll.
- Location: written to both. Switches push at once; a 3DFP-side move (Quick Scan) comes back on the poll;
  a Spoolman-side edit is pushed by the reconcile that follows each poll.
- Deleted in 3DFP -> archived in Spoolman; archived in Spoolman -> 0 g in 3DFP (its Empty location).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .config import Printer, Settings, norm
from .slots import SlotMap
from .spoolman import color_direction, error_text, parse_colors, spool_colors
from .spoolman import (Spoolman, archive_spool, create_spool, extra_value, find_or_create_filament,
                       find_or_create_vendor, lacks_price, spool_label)
from .tdfp import conflict_occupant, Tdfp, TdfpError, error_text

log = logging.getLogger("spoolswitch.sync")
SHELF = "shelf"  # 3DFP's name for "no location"


def ext_id(spool_id: int) -> str:
    return f"spoolman:{spool_id}"


def parse_ext(v: str | None) -> int | None:
    if v and v.startswith("spoolman:") and v[9:].isdigit():
        return int(v[9:])
    return None


def to_tdfp_location(loc: str | None) -> str | None:
    """Spoolman text -> 3DFP location (None clears it, which 3DFP shows as 'Shelf')."""
    loc = (loc or "").strip()
    return None if not loc or loc.lower() == SHELF else loc


def from_tdfp_location(loc: str | None) -> str:
    loc = (loc or "").strip()
    return "Shelf" if not loc or loc.lower() == SHELF else loc


def same_location(a: str | None, b: str | None) -> bool:
    return (to_tdfp_location(a) or "").lower() == (to_tdfp_location(b) or "").lower()


# ---- slot names: SpoolSwitch "Den C" <-> 3DFP AMS-style "<unit> Slot 3" ------------------
# "... Slot 3" or 3DFP's own "Printer: Q2 (M4nQmby), AMS: A-3" (unit letter, dash, slot number)
_SLOT_RXS = (re.compile(r"(ams\s*:?\s*[a-h]\s*-\s*)(\d+)\s*$", re.I),
             re.compile(r"(slot\s*#?\s*)(\d+)", re.I))


def _slot_match(loc: str):
    for rx in _SLOT_RXS:
        if m := rx.search(loc):
            return m
    return None


class LocationMap:
    """Translates slot locations between Spoolman text (LOCATION_FORMAT, e.g. "Den C") and 3DFP's
    printer/AMS slot locations. A printer's 3DFP pattern comes from config (`tdfp_slot`) or is learned
    from the location names 3DFP reports for spools already loaded in that printer."""

    def __init__(self, printers: list[Printer], slotmap: SlotMap, fmt: str) -> None:
        self.printers, self.slotmap, self.fmt = printers, slotmap, fmt
        self.templates: dict[str, str] = {}
        self.source: dict[str, str] = {}
        self.raw: dict[str, int] = {}
        for p in printers:
            if p.tdfp_slot:
                if "{n}" not in p.tdfp_slot:
                    raise ValueError(f"printer {p.name}: tdfp_slot must contain {{n}}")
                self.templates[p.name], self.source[p.name] = p.tdfp_slot, "config"

    def _printer_for(self, prefix: str) -> Printer | None:
        key = norm(prefix)
        best, best_len, tie = None, 0, False
        for p in self.printers:
            for tok in {p.name, p.alias, p.label, *p.aliases}:
                t = norm(tok)
                if t and t in key:
                    if len(t) > best_len:
                        best, best_len, tie = p, len(t), False
                    elif len(t) == best_len and best is not p:
                        tie = True
        return None if tie else best

    def learn(self, locations) -> None:
        self.raw = {}
        for loc in locations:
            loc = (loc or "").strip()
            if loc:
                self.raw[loc] = self.raw.get(loc, 0) + 1
        found: dict[str, set[str]] = {}
        for loc in self.raw:
            m = _slot_match(loc)
            if not m:
                continue
            p = self._printer_for(loc[:m.start()])
            if p and self.source.get(p.name) != "config":
                found.setdefault(p.name, set()).add(loc[:m.start(2)] + "{n}" + loc[m.end(2):])
        for name, tmpls in found.items():
            if self.templates.get(name) in tmpls:
                continue  # current pattern still confirmed
            if len(tmpls) == 1:
                self.templates[name], self.source[name] = tmpls.pop(), "learned"
            else:
                log.warning("printer %s: several 3DFP slot patterns %s; set tdfp_slot in config.yaml", name, tmpls)

    def _match_tdfp(self, loc: str):
        for name, tmpl in self.templates.items():
            a, b = tmpl.split("{n}", 1)
            m = re.fullmatch(re.escape(a.strip()) + r"\s*(\d+)\s*" + re.escape(b.strip()), loc.strip(), re.I)
            if m:
                idx = int(m.group(1)) - 1
                p = self.slotmap.printer(name)
                if 0 <= idx < p.slots:
                    return name, idx
        return None

    def to_tdfp(self, loc: str | None) -> tuple[bool, str | None]:
        """(ok, value). ok=False: a slot whose 3DFP name isn't known yet (don't send anything)."""
        loc = (loc or "").strip()
        if not loc or loc.lower() == SHELF:
            return True, None
        if self._match_tdfp(loc):
            return True, loc  # already a 3DFP slot name
        slot = self.slotmap.resolve(loc)
        if slot:
            tmpl = self.templates.get(slot[0])
            return (True, tmpl.replace("{n}", str(slot[1] + 1))) if tmpl else (False, None)
        return True, loc

    def from_tdfp(self, loc: str | None) -> str:
        loc = (loc or "").strip()
        if not loc or loc.lower() == SHELF:
            return "Shelf"
        hit = self._match_tdfp(loc)
        if hit:
            return self.slotmap.printer(hit[0]).location(hit[1], self.fmt)
        return loc

    def canon(self, loc: str | None) -> str:
        loc = (loc or "").strip()
        if not loc or loc.lower() == SHELF:
            return SHELF
        hit = self._match_tdfp(loc) or self.slotmap.resolve(loc)
        return f"slot:{hit[0]}:{hit[1]}" if hit else loc.lower()

    def same(self, a: str | None, b: str | None) -> bool:
        return self.canon(a) == self.canon(b)

    def should_write(self, src: str | None, dst: str | None) -> bool:
        """Copy location src over dst? A bare "Shelf" only means "not in a printer", so it never
        replaces a more specific shelf (e.g. 3DFP "Den: Shelf 1"); it does replace a slot."""
        cs, cd = self.canon(src), self.canon(dst)
        if cs == cd:
            return False
        return not (cs == SHELF and not cd.startswith("slot:"))

    def is_slot(self, loc: str | None) -> bool:
        """A printer slot by either side's name, including 3DFP slots of printers SpoolSwitch doesn't have."""
        return self.canon(loc).startswith("slot:") or bool(_slot_match((loc or "").strip()))

    def status(self) -> list[dict]:
        out = []
        for p in self.printers:
            tmpl = self.templates.get(p.name)
            out.append({"printer": p.name, "pattern": tmpl, "source": self.source.get(p.name),
                        "slots": [{"spoolswitch": p.location(i, self.fmt),
                                   "tdfp": tmpl.replace("{n}", str(i + 1)) if tmpl else None}
                                  for i in range(p.slots)]})
        return out


# ---- colour / matching -----------------------------------------------------------------
def _hex_rgb(h: str | None):
    h = (h or "").split(",")[0].strip().lstrip("#")
    if len(h) not in (6, 8):  # 8: with an opacity, which says nothing about the color
        return None
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _lab(rgb):
    def lin(c):
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in rgb)
    x = (r * .4124 + g * .3576 + b * .1805) / .95047
    y = r * .2126 + g * .7152 + b * .0722
    z = (r * .0193 + g * .1192 + b * .9505) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def delta_e(a: str | None, b: str | None) -> float | None:
    ra, rb = _hex_rgb(a), _hex_rgb(b)
    if not ra or not rb:
        return None
    return math.dist(_lab(ra), _lab(rb))


def match_score(t: dict, s: dict, tolerance: float, same=same_location) -> float:
    """Higher is better; 0 = no match. t = 3DFP spool, s = Spoolman spool."""
    f = s.get("filament") or {}
    vendor = norm((f.get("vendor") or {}).get("name"))
    brand = norm(t.get("brand") or t.get("brand_name"))
    if not brand or not vendor or (brand not in vendor and vendor not in brand):
        return 0
    mat_t, mat_s = norm(t.get("material")), norm(f.get("material"))
    if not mat_t or not mat_s or not (mat_t.startswith(mat_s) or mat_s.startswith(mat_t)):
        return 0
    score = 4.0
    # Either side may have one color of a multicolor filament, or all: the nearest two are the ones to compare.
    de = min((d for a in parse_colors(t.get("rgb")) for c in spool_colors(s) if (d := delta_e(a, c)) is not None),
             default=None)
    name_hit = norm(t.get("color")) and norm(t.get("color")) in norm(f.get("name"))
    if de is not None:
        if de > tolerance and not name_hit:
            return 0
        score += 3 * max(0.0, 1 - de / max(tolerance, 1))
    elif not name_hit:
        return 0
    if name_hit:
        score += 1
    rt, rs = t.get("remaining_grams"), s.get("remaining_weight")
    if rt is not None and rs is not None:
        score += max(0.0, 1 - abs(float(rt) - float(rs)) / 300)  # tells duplicates apart
    if same(t.get("location"), s.get("location")):
        score += 0.5
    return score


# ---- persisted state -------------------------------------------------------------------
class SyncDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);"
            "CREATE TABLE IF NOT EXISTS tdfp_cache (code TEXT PRIMARY KEY, data TEXT);")
        self.db.commit()

    def get(self, k: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?,?)", (k, json.dumps(v)))
        self.db.commit()

    def cache_put(self, spools: list[dict]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO tdfp_cache (code, data) VALUES (?,?)",
                            [(s["short_code"].upper(), json.dumps(s)) for s in spools if s.get("short_code")])
        self.db.commit()

    def cache_update(self, code: str, **fields) -> None:
        cur = self.cache_get(code)
        if cur is not None:
            cur.update(fields)
            self.cache_put([cur])

    def cache_del(self, codes: list[str]) -> None:
        self.db.executemany("DELETE FROM tdfp_cache WHERE code=?", [(c.upper(),) for c in codes])
        self.db.commit()

    def cache_get(self, code: str) -> dict | None:
        row = self.db.execute("SELECT data FROM tdfp_cache WHERE code=?", (code.upper(),)).fetchone()
        return json.loads(row[0]) if row else None

    def cache_all(self) -> list[dict]:
        return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM tdfp_cache")]


# ---- the engine ------------------------------------------------------------------------
@dataclass
class Sync:
    settings: Settings
    spoolman: Spoolman
    tdfp: Tdfp
    db: SyncDB
    locmap: LocationMap
    log_lines: list[dict] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _weight_due: float = 0.0

    def __post_init__(self) -> None:
        self.log_lines = self.db.get("log") or []
        for name, tmpl in (self.db.get("slot_templates") or {}).items():
            if name in self.locmap.slotmap.printers and self.locmap.source.get(name) != "config":
                self.locmap.templates[name], self.locmap.source[name] = tmpl, "learned"
        self._relearn()

    def _relearn(self) -> None:
        """Learn slot patterns from 3DFP data. Once learned, a pattern is kept (saved), so a printer
        whose slots are all empty in 3DFP right now stays mapped."""
        self.locmap.learn(t.get("location") for t in self.db.cache_all())
        learned = {n: t for n, t in self.locmap.templates.items() if self.locmap.source.get(n) == "learned"}
        if learned != (self.db.get("slot_templates") or {}):
            self.db.set("slot_templates", learned)

    @property
    def enabled(self) -> bool:
        return self.tdfp.enabled

    def note(self, level: str, msg: str) -> None:
        getattr(log, level)(msg)
        self.log_lines.insert(0, {"ts": time.time(), "level": level, "msg": msg})
        del self.log_lines[200:]
        self.db.set("log", self.log_lines)  # survives restarts and updates

    # -- link lookups --------------------------------------------------------------
    def _code(self, s: dict) -> str | None:
        c = extra_value(s, self.settings.link_field)
        return c.upper() if c else None

    def links(self, sm_spools: list[dict]) -> dict[str, dict]:
        """3DFP code -> Spoolman spool, from the Spoolman extra field and 3DFP external_id."""
        by_id = {s["id"]: s for s in sm_spools}
        out = {c: s for s in sm_spools if (c := self._code(s))}
        for t in self.db.cache_all():
            sid = parse_ext(t.get("external_id"))
            code = t["short_code"].upper()
            if sid in by_id and code not in out:
                out[code] = by_id[sid]
        return out

    def _real(self, code: str) -> str:
        """3DFP short codes are case-sensitive; SpoolSwitch matches them case-insensitively.
        Send the API the code exactly as 3DFP reported it."""
        cached = self.db.cache_get(code)
        return (cached or {}).get("short_code") or code

    # -- pushes --------------------------------------------------------------------
    async def _patch(self, updates: list[dict], what: str) -> list[dict]:
        if not updates or not self.enabled:
            return []
        updates = [{**u, "short_code": self._real(u["short_code"])} for u in updates]
        try:
            res = await self.tdfp.patch_many(updates)
        except (TdfpError, httpx.HTTPError) as exc:
            self.note("warning", f"3DFP {what} failed: {exc}")
            return []
        failed = [(r["short_code"], e) for r in res if (e := error_text(r))]
        for code, e in failed:
            hint = ""
            if "invalid_location" in e:
                hint = (" (no such location in 3DFP: create it in My Locations, or if a printer was renamed or an AMS "
                        "moved there, check that the new name still contains the printer's name or an alias)")
            self.note("warning", f"3DFP {what} {code}: {e}{hint}")
        ok = len(res) - len(failed)
        if ok:
            self.note("info", f"3DFP {what}: {ok} spool(s) updated")
        for upd, r in zip(updates, res):
            if error_text(r):
                continue
            fields = {k: v for k, v in upd.items() if k != "short_code"}
            if "location" in upd and "location" in r:
                sent, got = upd["location"], r.get("location")
                if (sent or "shelf").strip().lower() != (got or "shelf").strip().lower():
                    self.note("warning", f"3DFP stored location '{got}' for {upd['short_code']} "
                                         f"(SpoolSwitch sent '{sent}')")
                fields["location"] = got  # cache what 3DFP really has
            self.db.cache_update(upd["short_code"], **fields)
        return res

    async def push_moves(self, changes: list[dict]) -> None:
        """changes: [{spool_id, new}] in the order they were applied (parked spools first)."""
        if not self.enabled or not changes:
            return
        try:
            sm = {s["id"]: s for s in await self.spoolman.spools()}
        except httpx.HTTPError:
            return
        code_of = {s["id"]: c for c, s in self.links(list(sm.values())).items()}
        updates = []
        for c in changes:
            if c["spool_id"] not in code_of:
                continue
            ok, val = self.locmap.to_tdfp(c["new"])
            if not ok:
                pending = self.db.get("pending") or {}
                pending[str(c["spool_id"])] = c["new"]
                self.db.set("pending", pending)
                self.note("warning", f"no 3DFP slot known for '{c['new']}' yet; {code_of[c['spool_id']]} will be "
                                     "moved in 3DFP once the printer is mapped (see Slot mapping on /link)")
                continue
            updates.append({"short_code": code_of[c["spool_id"]], "location": val})
        res = await self._patch(updates, "location")
        # 3DFP can rename a printer or move an AMS to another printer, and its slots follow. A slot name
        # SpoolSwitch learned earlier is then unknown there: relearn names from a full list and retry once.
        bad = {r["short_code"].upper() for r in res if "invalid_location" in (error_text(r) or "")}
        if bad:
            await self.refresh_names("a location was refused")
            retry = []
            for c in changes:
                code = code_of.get(c["spool_id"])
                if code and code.upper() in bad:
                    ok, val = self.locmap.to_tdfp(c["new"])
                    sent = next(u["location"] for u in updates if u["short_code"].upper() == code.upper())
                    if ok and val != sent:
                        retry.append({"short_code": code, "location": val})
            if retry:
                res = res + await self._patch(retry, "location (retry with relearned names)")
        await self._resolve_conflicts(res, updates, sm, code_of)

    async def _resolve_conflicts(self, res: list[dict], updates: list[dict], sm: dict, code_of: dict) -> None:
        """3DFP 2.379: a move into an AMS slot that already holds a spool fails with location_conflict and names
        the spool that's there. When Spoolman has that spool somewhere else, 3DFP is just behind: move it there
        in 3DFP, then retry the move once. If Spoolman also has it in that slot, say so and leave it."""
        spool_of = {c.upper(): sid for sid, c in code_of.items()}
        fix, retry = [], []
        for r in res:
            if "location_conflict" not in (error_text(r) or ""):
                continue
            mine = r["short_code"].upper()
            sent = next((u["location"] for u in updates if self._real(u["short_code"]).upper() == mine), None)
            occ = conflict_occupant(r, set(spool_of) | {s["short_code"].upper() for s in self.db.cache_all()
                                                       if s.get("short_code")}, mine)
            if not occ or sent is None:
                continue
            sid = spool_of.get(occ)
            where = (sm.get(sid) or {}).get("location") if sid else None
            ok, val = self.locmap.to_tdfp(where) if where is not None else (False, None)
            if ok and (val or "shelf").strip().lower() != sent.strip().lower():
                fix.append({"short_code": occ, "location": val})
                retry.append({"short_code": mine, "location": sent})
                self.note("info", f"3DFP had {occ} in '{sent}'; Spoolman has it at '{where}': moving it there first")
            else:
                why = (f"Spoolman also has spool #{sid} at '{where}': two spools claim that slot" if sid
                       else "that spool isn't linked to Spoolman")
                self.note("warning", f"3DFP slot '{sent}' already holds {occ}; {why}. Move one of them in 3DFP or Spoolman")
        if fix:
            await self._patch(fix, "location (clearing an occupied slot)")
            await self._patch(retry, "location (retry after clearing the slot)")

    async def refresh_names(self, why: str) -> None:
        """Full spool list (one request) into the cache, then relearn 3DFP slot names. The changes-only poll
        doesn't show renames that don't touch a spool's record, so this also runs once a day."""
        try:
            res = await self.tdfp.spools()
        except (TdfpError, httpx.HTTPError) as exc:
            self.note("warning", f"3DFP full refresh failed: {exc}")
            return
        old = dict(self.locmap.templates)
        self.db.cache_put(res["data"])
        self._relearn()
        self.db.set("last_full", time.time())
        changed = {n: t for n, t in self.locmap.templates.items() if old.get(n) != t}
        for name, tmpl in changed.items():
            self.note("info", f"{name}: 3DFP slot names now '{tmpl}' ({why})")

    async def push_weights(self, sm_spools: list[dict] | None = None) -> None:
        if not self.enabled or self.settings.tdfp_weight_push == "off":
            return
        sm_spools = sm_spools if sm_spools is not None else await self.spoolman.spools()
        updates = []
        for code, s in self.links(sm_spools).items():
            rem = s.get("remaining_weight")
            cached = self.db.cache_get(code)
            if rem is None or cached is None:
                continue
            grams = max(0, min(10000, round(float(rem))))
            if cached.get("remaining_grams") != grams:
                updates.append({"short_code": code, "remaining_grams": grams})
        await self._patch(updates, "weight")
        self.db.set("last_weight_push", time.time())

    def print_finished(self, printer: str) -> None:
        """Called by the watcher when a print ends; weights are pushed shortly after."""
        if self.enabled and self.settings.tdfp_weight_push == "after_print":
            self._weight_due = time.time() + 90  # give Moonraker time to report the last usage
            self.note("info", f"{printer}: print ended, weight push queued")

    # -- poll ----------------------------------------------------------------------
    async def poll(self) -> None:
        async with self._lock:
            await self._poll()

    async def _poll(self) -> None:
        if not self.enabled:
            return
        as_of = self.db.get("as_of")
        try:
            res = await self.tdfp.spools(updated_since=as_of)
        except (TdfpError, httpx.HTTPError) as exc:
            self.note("warning", f"3DFP poll failed: {exc}")
            return
        try:
            sm_spools = await self.spoolman.spools()
            sm_archived = await self.spoolman.archived_spools()
        except httpx.HTTPError as exc:
            self.note("warning", f"Spoolman unreachable during sync: {exc}")
            return
        first = as_of is None
        before = {t["short_code"].upper(): t for t in self.db.cache_all()}
        self.db.cache_put(res["data"])
        self._relearn()
        links = self.links(sm_spools)
        used_up = self.links(sm_archived)
        created = moved = archived = reweighed = 0
        for t in res["data"]:
            code = (t.get("short_code") or "").upper()
            if not code:
                continue
            s = links.get(code)
            if s is None:
                if not first and self.settings.tdfp_create_in_spoolman and self._linkable(t) \
                        and code not in used_up and t.get("remaining_grams") != 0:
                    if await self._create_from(t):
                        created += 1
                continue
            # 3DFP-side move (e.g. Quick Scan): apply to Spoolman unless it is just our own push echoing.
            prev = before.get(code)
            tdfp_moved = prev is None or not self.locmap.same(prev.get("location"), t.get("location"))
            if not first and tdfp_moved and self.locmap.should_write(t.get("location"), s.get("location")):
                new = self.locmap.from_tdfp(t.get("location"))
                try:
                    await self.spoolman.set_location(s["id"], new)
                    s["location"] = new
                    moved += 1
                    self.note("info", f"{code} moved in 3DFP → Spoolman #{s['id']} location '{new}'")
                except httpx.HTTPError as exc:
                    self.note("warning", f"Spoolman update for #{s['id']} failed: {exc}")
            # Weight edited in 3DFP (someone weighed the spool): copy it to Spoolman. Our own pushes
            # are already in the cache, so they don't count as a change here.
            new_g = t.get("remaining_grams")
            cur = s.get("remaining_weight")
            if (not first and prev is not None and new_g is not None
                    and new_g != prev.get("remaining_grams")
                    and (cur is None or round(float(cur)) != new_g)):
                try:
                    await self.spoolman.patch(s["id"], {"remaining_weight": float(new_g)})
                    s["remaining_weight"] = float(new_g)
                    reweighed += 1
                    self.note("info", f"{code} weight set to {new_g} g in 3DFP → Spoolman #{s['id']}")
                except httpx.HTTPError as exc:
                    self.note("warning", f"Spoolman weight for #{s['id']} failed: {exc}")
        for code in res["deleted"]:
            code = str(code).upper()
            s = links.get(code)
            if s and not s.get("archived"):
                try:
                    await archive_spool(self.spoolman, s["id"])
                    archived += 1
                    self.note("info", f"{code} deleted in 3DFP → Spoolman #{s['id']} archived")
                except httpx.HTTPError as exc:
                    self.note("warning", f"archiving #{s['id']} failed: {exc}")
        self.db.cache_del([str(c) for c in res["deleted"]])
        if res.get("as_of"):
            self.db.set("as_of", res["as_of"])
        self.db.set("last_poll", time.time())
        if first:
            self.note("info", f"3DFP first sync: {len(res['data'])} spools cached")
        elif created or moved or archived or reweighed or res["data"]:
            self.note("info", f"3DFP poll: {len(res['data'])} changed, {created} created, "
                              f"{moved} moved, {reweighed} reweighed, {archived} archived")
        await self._reconcile_locations()

    def _linkable(self, t: dict) -> bool:
        """Only auto-create spools added to 3DFP after the link wizard ran (3DFP has no created date,
        so 'new' = a code that wasn't in 3DFP when the wizard ran)."""
        if not self.db.get("linked_at"):
            return False  # before the wizard, unknown spools may already exist in Spoolman
        return t["short_code"].upper() not in set(self.db.get("known_codes") or [])

    async def _reconcile_locations(self, baseline: bool = False) -> None:
        """Push location changes made on the Spoolman side (edited in Spoolman, or a switch that couldn't
        be sent at the time). A location that merely *differs* between the two is never "corrected":
        nothing says which side is current. baseline=True records the current state and sends nothing."""
        try:
            sm_spools = await self.spoolman.spools()
        except httpx.HTTPError:
            return
        seen = self.db.get("sm_seen") or {}
        pending = self.db.get("pending") or {}
        updates, ext, new_seen = [], [], {}
        for code, s in self.links(sm_spools).items():
            cached = self.db.cache_get(code)
            key, cur = str(s["id"]), s.get("location") or ""
            new_seen[key] = cur
            if cached is None:
                continue
            if cached.get("external_id") != ext_id(s["id"]):
                ext.append({"short_code": code, "external_id": ext_id(s["id"])})
            if baseline:
                continue
            changed = key in seen and not self.locmap.same(seen[key], cur)
            if not (changed or key in pending):
                continue
            if key in pending and not self.locmap.same(pending[key], cur):
                pending.pop(key)  # moved again since; the current location is what counts
                if not changed:
                    continue
            if self.locmap.should_write(cur, cached.get("location")):
                ok, val = self.locmap.to_tdfp(cur)
                if not ok:
                    pending[key] = cur
                    continue
                updates.append({"short_code": code, "location": val})
            pending.pop(key, None)
        self.db.set("sm_seen", new_seen)
        self.db.set("pending", pending)
        await self._patch(ext, "link repair")
        await self._empty_archived()
        # spools leaving a slot first, so an occupied slot never blocks the move in
        updates.sort(key=lambda u: u["location"] is not None)
        await self._patch(updates, "location (changed in Spoolman)")

    async def push_slots(self) -> dict:
        """User-triggered: make 3DFP's printer slots match Spoolman (which SpoolSwitch keeps current)."""
        sm_spools = await self.spoolman.spools()
        outs, ins, unmapped = [], [], set()
        for code, s in self.links(sm_spools).items():
            cached = self.db.cache_get(code)
            if cached is None:
                continue
            cur, there = s.get("location") or "", cached.get("location")
            if self.locmap.same(cur, there):
                continue
            in_slot_sm = self.locmap.slotmap.resolve(cur)
            in_slot_3dfp = self.locmap.canon(there).startswith("slot:")
            if not in_slot_sm and not in_slot_3dfp:
                continue  # shelf differences are left alone
            ok, val = self.locmap.to_tdfp(cur)
            if not ok:
                unmapped.add(in_slot_sm[0])
                continue
            (ins if in_slot_sm else outs).append({"short_code": code, "location": val})
        await self._patch(outs + ins, "slots copied from Spoolman")
        await self._reconcile_locations(baseline=True)
        return {"moved_out": len(outs), "moved_in": len(ins), "unmapped_printers": sorted(unmapped)}

    async def _empty_archived(self) -> None:
        """A linked spool archived in Spoolman is used up: set it to 0 g in 3DFP, which moves it to
        3DFP's Empty location (per the user's empty-spool preference there)."""
        try:
            archived = await self.spoolman.archived_spools()
            in_use = self.links(await self.spoolman.spools())
        except httpx.HTTPError:
            return
        updates = []
        for s in archived:
            code = self._code(s)
            if not code:  # linked only through 3DFP's external_id
                code = next((t["short_code"] for t in self.db.cache_all()
                             if parse_ext(t.get("external_id")) == s["id"]), None)
            cached = self.db.cache_get(code) if code else None
            if code and code.upper() in in_use:
                continue        # another spool with the same 3DFP number is still in use
            if cached and cached.get("remaining_grams") not in (0, None):
                updates.append({"short_code": code, "remaining_grams": 0})
        if updates:
            await self._patch(updates, "archived in Spoolman → emptied")

    # -- archive, restore and delete on the Spools page ------------------------------
    def _code_of(self, s: dict) -> str | None:
        """A spool's 3DFP number, from its own field or from 3DFP's side."""
        return self._code(s) or next((t["short_code"].upper() for t in self.db.cache_all()
                                      if parse_ext(t.get("external_id")) == s["id"]), None)

    def _shared(self, s: dict, others: list[dict], code: str) -> bool:
        return any(o["id"] != s["id"] and self._code_of(o) == code for o in others)

    async def spool_archived(self, s: dict, active: list[dict]) -> str:
        """Just archived in Spoolman: 0 g in 3DFP now, not at the next sync. Returns what happened there."""
        code = self._code_of(s) if self.enabled else None
        if not code or not self.db.cache_get(code):
            return ""
        if self._shared(s, active, code):
            return "3DFP left alone: another spool has the same 3DFP number"
        res = await self._patch([{"short_code": code, "remaining_grams": 0}], "archived on the Spools page")
        return "0 g in 3DFP" if res and not error_text(res[0]) else "3DFP didn't take it; the next sync tries again"

    async def spool_restored(self, s: dict, active: list[dict]) -> str:
        """Back in use in Spoolman: its weight and location go back to 3DFP, which had it as empty."""
        code = self._code_of(s) if self.enabled else None
        if not code or not self.db.cache_get(code):
            return ""
        if self._shared(s, active, code):
            return "3DFP left alone: another spool has the same 3DFP number"
        # Weight first: on its own, so a location 3DFP refuses can't hold it up.
        ups = []
        if s.get("remaining_weight") is not None:
            ups.append({"short_code": code, "remaining_grams": max(0, min(10000, round(float(s["remaining_weight"]))))})
        ok, val = self.locmap.to_tdfp(s.get("location"))
        if ok:
            ups.append({"short_code": code, "location": val})
        res = await self._patch(ups, "restored on the Spools page")
        return "restored in 3DFP" if res and not any(error_text(r) for r in res) else \
            "3DFP didn't take all of it: check the spool there"

    async def spool_weighed(self, s: dict, active: list[dict]) -> str:
        """Its weight was typed in on the Spools page: 3DFP gets it now, not after the next print."""
        code = self._code_of(s) if self.enabled and self.settings.tdfp_weight_push != "off" else None
        if not code or not self.db.cache_get(code):
            return ""
        if self._shared(s, active, code):
            return "3DFP left alone: another spool has the same 3DFP number"
        grams = max(0, min(10000, round(float(s["remaining_weight"]))))
        res = await self._patch([{"short_code": code, "remaining_grams": grams}], "weight from the Spools page")
        return f"{grams} g in 3DFP" if res and not error_text(res[0]) else "3DFP didn't take the weight; the daily update tries again"

    async def delete_in_3dfp(self, s: dict, others: list[dict]) -> str:
        """Before the spool is deleted in Spoolman. Raises when 3DFP refuses, so neither side loses it alone."""
        code = self._code_of(s)
        if not code:
            return ""
        if not self.enabled:
            return "3DFP sync is off, so it's still in 3DFP"
        if self._shared(s, others, code):
            return "kept in 3DFP: another spool has the same 3DFP number"
        await self.tdfp.delete(self._real(code))
        self.db.cache_del([code])
        self.note("info", f"{code} deleted in 3DFP (Spools page)")
        return "deleted in 3DFP"

    async def _create_from(self, t: dict, location: str | None = None) -> dict | None:
        code = t["short_code"].upper()
        try:
            vendor_id = await find_or_create_vendor(self.spoolman, t.get("brand") or t.get("brand_name") or "Unknown")
            name = " ".join(x for x in (t.get("material_type"), t.get("color")) if x) or t.get("color") or code
            fil = await find_or_create_filament(self.spoolman, vendor_id, name, t.get("material") or "",
                                                t.get("rgb"))
            await self.spoolman.ensure_text_field(self.settings.link_field, "3DFP code")
            s = await create_spool(self.spoolman, fil, t.get("remaining_grams"),
                                   location or self.locmap.from_tdfp(t.get("location")),
                                   {self.settings.link_field: t["short_code"]})
            if lacks_price(s) and self.settings.default_spool_price is not None:     # the filament may have one
                s = await self.spoolman.patch(s["id"], {"price": self.settings.default_spool_price})
        except httpx.HTTPError as exc:
            self.note("warning", f"creating {t['short_code']} in Spoolman failed: {error_text(exc)}")
            return None
        self.note("info", f"3DFP {code} → created Spoolman #{s['id']} ({spool_label(s)})")
        await self._patch([{"short_code": code, "external_id": ext_id(s["id"])}], "link")
        return s

    # -- scan of a label we don't know --------------------------------------------
    async def lookup(self, code: str) -> dict | None:
        """Unknown 3DFP label scanned: find or create its Spoolman spool now."""
        if not self.enabled:
            return None
        scanned, code = code, code.upper()
        sm_spools = await self.spoolman.spools()
        hit = self.links(sm_spools).get(code)
        if hit:
            if self._code(hit) != code:  # linked only through 3DFP's external_id: restore our side
                await self.spoolman.ensure_text_field(self.settings.link_field, "3DFP code")
                await self.spoolman.set_extra_text(hit["id"], self.settings.link_field, self._real(code))
            return hit
        try:
            t = await self.tdfp.spool(self._real(scanned) if self.db.cache_get(code) else scanned)
        except (TdfpError, httpx.HTTPError) as exc:
            self.note("warning", f"3DFP lookup {scanned} failed: {exc}")
            return None
        if not t:
            return None
        self.db.cache_put([t])
        self._relearn()
        sid = parse_ext(t.get("external_id"))
        if sid and (s := next((x for x in sm_spools if x["id"] == sid), None)):
            await self.spoolman.ensure_text_field(self.settings.link_field, "3DFP code")
            await self.spoolman.set_extra_text(sid, self.settings.link_field, t["short_code"])
            return s
        if self.settings.tdfp_create_in_spoolman and self.db.get("linked_at") \
                and code not in set(self.db.get("known_codes") or []) and t.get("remaining_grams") != 0 \
                and code not in self.links(await self.spoolman.archived_spools()):
            return await self._create_from(t)
        return None

    # -- link wizard ---------------------------------------------------------------
    async def candidates(self) -> dict:
        res = await self.tdfp.spools()  # full list (one request)
        self.db.cache_put(res["data"])
        self._relearn()
        if res.get("as_of") and not self.db.get("as_of"):
            self.db.set("as_of", res["as_of"])
        sm_spools = await self.spoolman.spools()
        links = self.links(sm_spools)
        archived = self.links(await self.spoolman.archived_spools())
        linked_sm = {s["id"] for s in links.values()}
        free_t = [t for t in res["data"] if t.get("short_code") and t["short_code"].upper() not in links]
        free_s = [s for s in sm_spools if s["id"] not in linked_sm]
        # Used up: archived in Spoolman, or empty in 3DFP. There's nothing to link or create for those.
        used_up = [t for t in free_t if t["short_code"].upper() in archived]
        free_t = [t for t in free_t if t["short_code"].upper() not in archived]
        empty = lambda t: t.get("remaining_grams") == 0
        scored = sorted(((match_score(t, s, self.settings.color_tolerance, self.locmap.same), i, j)
                         for i, t in enumerate(free_t) for j, s in enumerate(free_s)
                         if not (empty(t) and (s.get("remaining_weight") or 0) > 0)), reverse=True)
        used_t, used_s, pairs = set(), set(), []
        for sc, i, j in scored:
            if sc <= 0:
                break
            if i in used_t or j in used_s:
                continue
            used_t.add(i); used_s.add(j)
            pairs.append({"code": free_t[i]["short_code"], "spool_id": free_s[j]["id"],
                          "score": round(sc, 2), "tdfp": _t_summary(free_t[i]), "spoolman": _s_summary(free_s[j])})
        return {
            "linked": [{"code": c, "spool_id": s["id"], "spoolman": _s_summary(s),
                        "tdfp": _t_summary(self.db.cache_get(c) or {"short_code": c})}
                       for c, s in sorted(links.items(), key=lambda kv: kv[1]["id"])],
            "pairs": sorted(pairs, key=lambda p: p["score"]),
            "tdfp_only": [_t_summary(t) for i, t in enumerate(free_t) if i not in used_t and not empty(t)],
            "used_up": [{**_t_summary(t), "spool_id": (archived.get(t["short_code"].upper()) or {}).get("id")}
                        for t in used_up + [t for i, t in enumerate(free_t) if i not in used_t and empty(t)]],
            "spoolman_only": [{**_s_summary(s), "same_as": (links.get(self._code(s) or "") or {}).get("id")} for j, s in enumerate(free_s) if j not in used_s],
        }

    async def apply_links(self, pairs: list[dict], create_codes: list[str]) -> dict:
        await self.spoolman.ensure_text_field(self.settings.link_field, "3DFP code")
        sm = {s["id"]: s for s in await self.spoolman.spools()}
        done, updates = 0, []
        for p in pairs:
            code, sid = p["code"].upper(), int(p["spool_id"])
            if sid not in sm:
                continue
            await self.spoolman.set_extra_text(sid, self.settings.link_field, self._real(code))
            updates.append({"short_code": code, "external_id": ext_id(sid)})
            done += 1
        await self._patch(updates, "link")
        created = 0
        taken = self.links(await self.spoolman.spools()).keys() | self.links(await self.spoolman.archived_spools()).keys()
        for code in create_codes:
            if code.upper() in taken:       # a second one would be a duplicate
                self.note("warning", f"{code} not created: Spoolman already has a spool with that 3DFP number")
                continue
            t = self.db.cache_get(code)
            if t and await self._create_from(t):
                created += 1
        self.db.set("linked_at", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        self.db.set("known_codes", [t["short_code"].upper() for t in self.db.cache_all()])
        self.note("info", f"link wizard: {done} linked, {created} created in Spoolman")
        # weights follow Spoolman; locations are NOT pushed here: where the two disagree nothing says
        # which is current (use "Copy printer slots" on /link deliberately). Record the baseline.
        await self.push_weights()
        await self._reconcile_locations(baseline=True)
        return {"linked": done, "created": created}

    # -- scheduler -----------------------------------------------------------------
    async def run(self) -> None:
        if not self.enabled:
            log.info("3DFP sync off (no TDFP_API_KEY)")
            return
        poll_every = max(60, self.settings.tdfp_poll_minutes) * 60
        next_poll = 0.0
        while True:
            now = time.time()
            try:
                if now >= next_poll:
                    await self.poll()
                    next_poll = now + poll_every
                if self._weight_due and now >= self._weight_due:
                    self._weight_due = 0
                    await self.push_weights()
                last = self.db.get("last_weight_push") or 0
                if self.settings.tdfp_weight_push != "off" and now - last > 86400:
                    await self.push_weights()  # daily reconcile
                if self.db.get("linked_at") and now - (self.db.get("last_full") or 0) > 86400:
                    await self.refresh_names("daily check")
            except Exception as exc:  # keep the loop alive
                self.note("error", f"sync loop error: {exc!r}")
            await asyncio.sleep(30)

    def quota(self) -> dict | None:
        """This month's 3DFP quota, from the last reply's headers (kept across restarts). It resets at 00:00 UTC on
        the 1st, so a figure from an earlier month is shown as a full quota."""
        q = self.tdfp.quota or self.db.get("quota")
        if not q:
            return None
        then, now = time.gmtime(q["at"]), time.gmtime()
        stale = (then.tm_year, then.tm_mon) != (now.tm_year, now.tm_mon)
        return {"limit": q["limit"], "remaining": q["limit"] if stale else q["remaining"],
                "used": 0 if stale else q["limit"] - q["remaining"], "at": q["at"], "reset_since": stale}

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "linked_at": self.db.get("linked_at"),
            "last_poll": self.db.get("last_poll"),
            "last_weight_push": self.db.get("last_weight_push"),
            "requests_since_start": self.tdfp.requests,
            "quota": self.quota(),
            "weight_push": self.settings.tdfp_weight_push,
            "log": self.log_lines[:60],
            "slot_mapping": self.locmap.status(),
            "tdfp_locations": sorted(self.locmap.raw.items(), key=lambda kv: kv[0].lower()),
        }


def _t_summary(t: dict) -> dict:
    return {"code": t.get("short_code") or "", "brand": t.get("brand") or t.get("brand_name") or "",
            "material": " ".join(x for x in (t.get("material"), t.get("material_type")) if x),
            "color": t.get("color") or "", "rgb": next((f"#{c}" for c in parse_colors(t.get("rgb"))), ""),
            "colors": [f"#{c}" for c in parse_colors(t.get("rgb"))],
            "remaining": t.get("remaining_grams"), "location": from_tdfp_location(t.get("location"))}


def _s_summary(s: dict) -> dict:
    colors = spool_colors(s)
    return {"id": s["id"], "label": spool_label(s), "rgb": colors[0] if colors else "", "colors": colors,
            "color_direction": color_direction(s),
            "remaining": round(s["remaining_weight"]) if s.get("remaining_weight") is not None else None,
            "location": s.get("location") or ""}
