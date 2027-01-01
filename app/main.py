"""SpoolSwitch web app (stage 1): scan-to-switch against Spoolman + active-spool watcher."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, creality_tags, labels, qidi_tags, spool_labels, stock
from .auth import COOKIE, KEEP, Auth, AuthError, is_open
from .colors import Colors
from .config import Settings, load_settings
from .measure import Measure
from .slots import SlotMap, build_assignments, parse_scan
from .spoolman import Spoolman, extra_value, summarize
from .spoolman import color_direction, error_text, lacks_price, spool_colors, spool_label
from .switch import History, SwitchError, Switcher
from .sync import Sync, SyncDB
from .tdfp import Tdfp, TdfpError
from .temps import Temps
from .watcher import Watcher

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("spoolswitch")


class SwitchReq(BaseModel):
    slot: str
    spool_id: int
    link_code: str | None = None


class MoveReq(BaseModel):
    location: str


class EditReq(BaseModel):
    """Only what is sent gets written. A temperature is [from, to]; null empties it."""
    nozzle: list[int] | None = None
    bed: list[int] | None = None
    weight: float | None = None


class SlotReq(BaseModel):
    slot: str


class ScanReq(BaseModel):
    text: str


class UndoReq(BaseModel):
    history_id: int


class LinkPair(BaseModel):
    code: str
    spool_id: int


class TagBytes(BaseModel):
    value: str                     # what a QIDI tag holds, as hex without the zeros after it


class StockItem(BaseModel):
    id: int
    profiles: dict[str, str | None] = {}
    settings: dict[str, int | float | bool | None] = {}


class Measured(BaseModel):
    id: int                        # the filament
    td: float | None = None        # only what is sent gets written; null empties it
    color: str | None = None
    measured: str | None = None


class TagWritten(BaseModel):
    uid: str
    kind: str                      # qidi or creality
    value: str                     # the QIDI bytes as hex, or the Creality material code
    color: str = ""                # RRGGBB: which color of a multicolor spool was written


class TagUid(BaseModel):
    uid: str
    kind: str = ""                 # what the tag holds, as in TagWritten; empty if unknown
    value: str = ""


class SignIn(BaseModel):
    user: str
    password: str
    code: str = ""
    keep: bool = False


class PasswordReq(BaseModel):
    password: str                  # the signed-in user's own, asked again for changes to the login
    new: str = ""
    user: str = ""


class CodeReq(BaseModel):
    code: str


class LinkReq(BaseModel):
    pairs: list[LinkPair] = []
    create: list[str] = []


def _page(name: str, *swaps: tuple[str, str]) -> HTMLResponse:
    """A static page with its scripts' addresses tied to the app version, so a browser or proxy holding an older
    copy of a script can't serve it with a newer page."""
    html = (STATIC / name).read_text(encoding="utf-8").replace(".js?v=2", f".js?v={__version__}")
    for a, b in swaps:
        html = html.replace(a, b)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def create_app(settings: Settings | None = None, http: httpx.AsyncClient | None = None) -> FastAPI:
    settings = settings or load_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per poll otherwise
    state: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = http or httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0))
        slotmap = SlotMap(settings.printers)
        sm = Spoolman(client, settings.spoolman_url)
        watcher = Watcher(settings.printers, slotmap, sm, client, settings.poll_seconds)
        db_path = settings.data_dir / "spoolswitch.db"
        from .sync import LocationMap
        sync = Sync(settings, sm, Tdfp(client, settings.tdfp_api_key), SyncDB(db_path),
                    LocationMap(settings.printers, slotmap, settings.location_format))
        sync.tdfp.on_quota = lambda q: sync.db.set("quota", q)
        switcher = Switcher(settings, slotmap, sm, watcher, History(db_path))
        temps = Temps(sm, sync, settings.data_dir)
        sync.on_import = temps.fill_imported
        colors = Colors(sm, sync, settings.data_dir)
        logos = spool_labels.Logos(client, settings.data_dir / "logos")
        state.update(measure=Measure(sm), temps=temps, colors=colors, stock=stock.Stock(sm, settings.data_dir), logos=logos, client=client, slotmap=slotmap, sm=sm, watcher=watcher, sync=sync, switcher=switcher)
        tasks = []
        if settings.watcher_enabled:
            tasks += [asyncio.create_task(watcher.run()), asyncio.create_task(sync.run())]
        try:
            yield
        finally:
            for t in tasks + [x.task for x in (temps, colors) if x.running]:
                t.cancel()
            if http is None:
                await client.aclose()

    app = FastAPI(title="SpoolSwitch", lifespan=lifespan)
    auth = Auth(settings.data_dir)

    @app.exception_handler(SwitchError)
    async def _switch_err(_: Request, exc: SwitchError):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status)

    @app.exception_handler(AuthError)
    async def _auth_err(_: Request, exc: AuthError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    async def _spools() -> list[dict]:
        try:
            return await state["sm"].spools()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")

    async def _archived() -> list[dict]:
        try:
            return await state["sm"].archived_spools()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")

    # ---- API ----------------------------------------------------------------------
    @app.middleware("http")
    async def fresh_pages(request: Request, call_next):
        """Pages are asked for again each time they're opened, so an update shows without a forced refresh."""
        res = await call_next(request)
        ctype = res.headers.get("content-type", "")
        if ctype.startswith("text/html") or (request.url.path.startswith("/static/") and request.url.path.endswith((".js", ".css"))):
            res.headers["Cache-Control"] = "no-cache"   # scripts too: a page update often comes with one
        return res

    def _set_cookie(request: Request, res: Response, token: str, keep: bool) -> None:
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
        res.set_cookie(COOKIE, token, max_age=KEEP if keep else None, httponly=True, samesite="lax", secure=https)

    @app.middleware("http")
    async def signed_in(request: Request, call_next):
        """With a user made, everything but the few open addresses in auth.py needs a signed-in device."""
        path, token = request.url.path, request.cookies.get(COOKIE)
        user, extended = auth.session(token)
        request.state.user = user
        if not user and not is_open(request.method, path) and auth.enabled:
            if request.method == "GET" and not path.startswith("/api/") and "text/html" in request.headers.get("accept", ""):
                to = path + (f"?{request.url.query}" if request.url.query else "")
                res = RedirectResponse(f"/login?next={quote(to, safe='/')}", 303)
            else:
                res = JSONResponse({"detail": "Sign in to SpoolSwitch first"}, 401)
            res.headers["Cache-Control"] = "no-store"
            return res
        res = await call_next(request)
        if extended and path != "/api/auth/logout":
            _set_cookie(request, res, token, True)
        return res

    # ---- Login: plain functions, so checking a password doesn't hold up the rest --------------------
    def _json_only(request: Request) -> None:
        """Another website can't send this content type here without the browser asking first."""
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            raise AuthError("Send JSON", 415)

    def _me(request: Request) -> str:
        if not request.state.user:
            raise AuthError("Sign in to SpoolSwitch first", 401)
        return request.state.user

    @app.get("/login")
    def login_page():
        return _page("login.html") if auth.enabled else RedirectResponse("/account", 303)

    @app.get("/account")
    def account_page():
        return _page("account.html")

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        about = auth.about(request.state.user) if request.state.user else {"user": None}
        return JSONResponse({"enabled": auth.enabled, **about}, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/setup", dependencies=[Depends(_json_only)])
    def auth_setup(req: SignIn, request: Request):
        name = auth.add_user(req.user, req.password, first=True)
        res = JSONResponse({"ok": True})
        _set_cookie(request, res, auth.new_session(name, True), True)
        return res

    @app.post("/api/auth/login", dependencies=[Depends(_json_only)])
    def auth_login(req: SignIn, request: Request):
        token = auth.sign_in(req.user, req.password, req.code, req.keep)
        if token is None:
            return {"ok": False, "need_code": True}
        res = JSONResponse({"ok": True})
        _set_cookie(request, res, token, req.keep)
        return res

    @app.post("/api/auth/logout")
    def auth_logout(request: Request):
        auth.sign_out(request.cookies.get(COOKIE))
        res = JSONResponse({"ok": True})
        res.delete_cookie(COOKIE)
        return res

    @app.post("/api/auth/password", dependencies=[Depends(_json_only)])
    def auth_password(req: PasswordReq, request: Request):
        me = _me(request)
        auth.verify(me, req.password)
        auth.set_password(me, req.new, keep_session=request.cookies.get(COOKIE, ""))
        return {"ok": True}

    @app.post("/api/auth/codes/start", dependencies=[Depends(_json_only)])
    def auth_codes_start(req: PasswordReq, request: Request):
        me = _me(request)
        auth.verify(me, req.password)
        return JSONResponse(auth.codes_start(me), headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/codes/confirm", dependencies=[Depends(_json_only)])
    def auth_codes_confirm(req: CodeReq, request: Request):
        return JSONResponse({"recovery": auth.codes_confirm(_me(request), req.code)}, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/codes/off", dependencies=[Depends(_json_only)])
    def auth_codes_off(req: PasswordReq, request: Request):
        me = _me(request)
        auth.verify(me, req.password)
        auth.codes_off(me)
        return {"ok": True}

    @app.post("/api/auth/users/add", dependencies=[Depends(_json_only)])
    def auth_users_add(req: PasswordReq, request: Request):
        auth.verify(_me(request), req.password)
        return {"user": auth.add_user(req.user, req.new)}

    @app.post("/api/auth/users/remove", dependencies=[Depends(_json_only)])
    def auth_users_remove(req: PasswordReq, request: Request):
        me = _me(request)
        auth.verify(me, req.password)
        if req.user.lower() == me.lower():
            raise AuthError("You can't remove yourself")
        auth.remove_user(req.user)
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/api/state")
    async def api_state():
        spools = await _spools()
        slotmap: SlotMap = state["slotmap"]
        asg = build_assignments(spools, slotmap)
        by_id = {s["id"]: s for s in spools}
        printers = []
        for p in settings.printers:
            st = state["watcher"].status[p.name]
            slots = []
            for i, label in enumerate(p.labels()):
                slot = (p.name, i)
                sid = asg.mapping.get(slot)
                slots.append({
                    "index": i, "label": label, "key": p.slot_key(i),
                    "location": p.location(i, settings.location_format),
                    "active": st.active_index == i, "external": p.is_external(i),
                    "spool": summarize(by_id[sid]) if sid in by_id else None,
                    "source": asg.source.get(slot),
                    "conflict": asg.conflicts.get(slot),
                })
            printers.append({
                "name": p.name, "alias": p.alias, "type": p.type, "slots": slots,
                "status": {"reachable": st.reachable, "spoolman_connected": st.spoolman_connected,
                           "note": st.note, "spool_id": st.spool_id},
            })
        return {"printers": printers, "park_location": settings.park_location,
                "secure_hint": bool(settings.public_url)}

    @app.get("/api/spools")
    async def api_spools(q: str = ""):
        spools = await _spools()
        slotmap: SlotMap = state["slotmap"]
        needle = q.strip().lower()
        out = []
        for s in spools:
            item = summarize(s)
            item["in_slot"] = slotmap.resolve(s.get("location")) is not None
            item["code"] = extra_value(s, settings.link_field)
            hay = f"{item['label']} {item['location']} {s['id']} {item['code'] or ''}".lower()
            if not needle or needle in hay:
                out.append(item)
        out.sort(key=lambda i: (i["in_slot"], i["label"].lower()))
        return out

    @app.get("/api/meta")
    async def api_meta():
        sync = state["sync"]
        return {"version": __version__, "tdfp": {"enabled": sync.enabled, "quota": sync.quota()}}

    @app.get("/api/export/spools")
    async def api_export_spools():
        """Read-only list of active spools for other tools (the Thingport filament shelf). Stable fields only."""
        out = []
        for s in await _spools():
            f = s.get("filament") or {}
            rem = s.get("remaining_weight")
            init = s.get("initial_weight") or f.get("weight")
            out.append({
                "id": s["id"],
                "brand": ((f.get("vendor") or {}).get("name") or "").strip(),
                "material": (f.get("material") or "").strip(),
                "name": (f.get("name") or "").strip(),
                "colors": spool_colors(s),
                "color_direction": color_direction(s),
                "remaining_g": round(rem) if rem is not None else None,
                "initial_g": round(init) if init else None,
                "location": s.get("location") or "",
                "code": extra_value(s, settings.link_field),
            })
        out.sort(key=lambda i: i["id"])
        return {"source": "spoolswitch", "version": 1, "spools": out}

    @app.get("/api/orca/slots")
    async def api_orca_slots():
        """What is loaded in each printer's slots, for the OrcaSlicer plugin: per printer an ordered list of
        slots (empty ones too) with the spool's color, material and temperatures. Read-only."""
        spools = await _spools()
        by_id = {s["id"]: s for s in spools}
        asg = build_assignments(spools, state["slotmap"])
        printers = []
        for p in settings.printers:
            slots = []
            for i, label in enumerate(p.labels()):
                sid = asg.mapping.get((p.name, i))
                s = by_id.get(sid) if sid is not None else None
                item = {"slot": i, "label": label, "spool_id": sid, "conflict": asg.conflicts.get((p.name, i), [])}
                if s:
                    f = s.get("filament") or {}
                    rem = s.get("remaining_weight")
                    item.update({
                        "brand": ((f.get("vendor") or {}).get("name") or "").strip(),
                        "material": (f.get("material") or "").strip(),
                        "name": (f.get("name") or "").strip(),
                        "colors": spool_colors(s),
                        "nozzle_temp": f.get("settings_extruder_temp"),
                        "bed_temp": f.get("settings_bed_temp"),
                        "density": f.get("density"),
                        "diameter": f.get("diameter"),
                        "remaining_g": round(rem) if rem is not None else None,
                        **state["stock"].for_slot(s, p.type),
                    })
                slots.append(item)
            printers.append({"name": p.name, "alias": p.alias, "host": p.host, "type": p.type, "slots": slots})
        return {"source": "spoolswitch", "version": 1, "printers": printers}

    # ---- OrcaSlicer profiles ---------------------------------------------------------
    @app.get("/orca")
    async def orca_page():
        return _page("orca.html")

    @app.get("/api/orca/profiles")
    async def api_orca_profiles():
        """Every filament in use with the stock OrcaSlicer profile picked for it on each kind of printer."""
        try:
            rows = await state["stock"].rows()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")
        return {"filaments": rows,
                "profiles": {k: [n for n in stock.catalog() if stock.available(n, k)] for k in stock.KINDS},
                "fields": [{"key": k, "name": n, "type": t, "unit": stock.unit(k)} for k, (n, t, _) in stock.SETTING_FIELDS.items()]}

    @app.post("/api/orca/profiles")
    async def api_orca_profiles_save(items: list[StockItem]):
        try:
            return await state["stock"].save([i.model_dump() for i in items])
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")

    def _is_archived(s: dict) -> dict:
        return {"kind": "unknown", "archived_id": s["id"],
                "error": f"#{s['id']} {summarize(s)['label']} is archived. Restore it on the Spools tab to use it."}

    @app.post("/api/resolve")
    async def api_resolve(req: ScanReq):
        res = parse_scan(req.text, state["slotmap"])
        if res["kind"] == "tdfp":
            code = res["code"].lower()
            spools = await _spools()
            hit = next((s for s in spools
                        if (extra_value(s, settings.link_field) or "").lower() == code), None)
            if not hit and state["sync"].enabled:
                hit = await state["sync"].lookup(res["code"])  # via 3DFP: linked by external_id, or new
            if hit:
                res = {"kind": "spool", "spool_id": hit["id"], "via": "3dfp", "code": res["code"]}
            elif old := next((s for s in await _archived() if (extra_value(s, settings.link_field) or "").lower() == code), None):
                return _is_archived(old)
            else:
                res["linked"] = False
        if res["kind"] == "tdfp_filament":
            sync = state["sync"]
            spools = await _spools()
            links = sync.links(spools) if sync.enabled else {}
            fid = res["filament_id"]
            hits = [s for code, s in links.items()
                    if (sync.db.cache_get(code) or {}).get("filament_id") == fid]
            if len(hits) == 1:
                res = {"kind": "spool", "spool_id": hits[0]["id"], "via": "3dfp-filament"}
            elif hits:
                return {"kind": "choose", "spools": [summarize(s) for s in hits],
                        "message": f"{len(hits)} spools of this filament: pick one"}
            else:
                return {"kind": "unknown", "error": "That's a 3DFP filament (swatch) label with no linked spool. "
                                                    "Scan the spool's own label, or pick it from the list."}
        if res["kind"] == "spool":
            spools = await _spools()
            hit = next((s for s in spools if s["id"] == res["spool_id"]), None)
            if not hit:
                old = next((s for s in await _archived() if s["id"] == res["spool_id"]), None)
                res = _is_archived(old) if old else {"kind": "unknown", "error": f"Spool #{res['spool_id']} isn't in Spoolman"}
            else:
                res["spool"] = summarize(hit)
        return res

    @app.post("/api/switch")
    async def api_switch(req: SwitchReq):
        return await state["switcher"].switch(req.slot, req.spool_id, req.link_code)

    @app.post("/api/unload")
    async def api_unload(req: SlotReq):
        return await state["switcher"].unload(req.slot)

    @app.post("/api/external/use", dependencies=[Depends(_json_only)])
    async def api_external_use(req: SlotReq):
        """Count usage on the spool in the external holder from now on, for when the printer doesn't report it."""
        slot = state["slotmap"].resolve(req.slot)
        p = state["slotmap"].printer(slot[0]) if slot else None
        if not p or not p.is_external(slot[1]):
            raise SwitchError("that isn't an external spool holder", 404)
        st = await state["watcher"].use_external(p)
        if st.active_index != slot[1] or st.spool_id is None or st.note:
            raise SwitchError(f"{p.label}: {st.note or 'not reachable'}", 502)
        return {"ok": True, "summary": f"{p.label} now counts on the external spool (#{st.spool_id})"}

    @app.post("/api/undo")
    async def api_undo(req: UndoReq):
        return await state["switcher"].undo(req.history_id)

    # ---- Spools page: one spool's label, tag and place, and the end of its life ----------------
    @app.get("/spools")
    async def spools_page():
        """The RFID page's list and spool view, with the label, location and archive parts switched on."""
        return _page("rfid.html", ('data-tab="rfid"', 'data-tab="spools"'), ("SpoolSwitch · RFID", "SpoolSwitch · Spools"))

    @app.get("/api/locations")
    async def api_locations():
        """Places a spool can go that aren't printer slots: those in use in Spoolman and those 3DFP knows."""
        sync, seen = state["sync"], {"shelf": "Shelf"}
        for loc in [s.get("location") or "" for s in await _spools()] + list(sync.locmap.raw):
            loc = loc.strip()
            if loc and loc.lower() != "empty" and not sync.locmap.is_slot(loc):
                seen.setdefault(loc.lower(), loc)
        return {"locations": sorted(seen.values(), key=str.lower)}

    @app.post("/api/spools/{spool_id}/location", dependencies=[Depends(_json_only)])
    async def api_spool_move(spool_id: int, req: MoveReq):
        if state["sync"].locmap.is_slot(req.location):
            raise SwitchError("That's a printer slot: pick it under its printer")
        if req.location.strip().lower() == "empty":
            raise SwitchError("3DFP keeps Empty for used-up spools: use Archive instead")
        return await state["switcher"].move(spool_id, req.location)

    @app.post("/api/spools/{spool_id}/edit", dependencies=[Depends(_json_only)])
    async def api_spool_edit(spool_id: int, req: EditReq):
        """Temperatures go on the filament, so on every spool of it; the weight left is the spool's own."""
        spools, sent = await _spools(), req.model_fields_set
        s = next((x for x in spools if x["id"] == spool_id), None)
        if not s:
            raise HTTPException(404, f"spool {spool_id} not found (archived?)")
        new = {}
        for key, name, low, high in (("nozzle", "Nozzle", 100, 500), ("bed", "Bed", 0, 200)):
            if key in sent:
                val = getattr(req, key)
                if val is not None and (len(val) != 2 or not all(low <= v <= high for v in val)):
                    raise HTTPException(400, f"{name}: use numbers from {low} to {high} °C")
                new[key + "_temp"] = sorted(val) if val else None
        if "weight" in sent and (req.weight is None or not 0 <= req.weight <= 10000):
            raise HTTPException(400, "Weight left: use a number from 0 to 10000 g")
        note = ""
        try:
            if new:
                await state["temps"].set_by_hand(s["filament"]["id"], new)
            if "weight" in sent:
                s = {**s, **await state["sm"].patch(spool_id, {"remaining_weight": req.weight})}
                if s.get("remaining_weight") is not None and abs(s["remaining_weight"] - req.weight) > 0.5:
                    note = f"Spoolman keeps it at {s['remaining_weight']:.0f} g, the most this spool can hold"
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")
        return {"ok": True, "note": note}

    @app.post("/api/spools/{spool_id}/archive", dependencies=[Depends(_json_only)])
    async def api_spool_archive(spool_id: int):
        s, others = await state["switcher"].set_archived(spool_id, True)
        return {"ok": True, "tdfp": await state["sync"].spool_archived(s, others)}

    @app.post("/api/spools/{spool_id}/restore", dependencies=[Depends(_json_only)])
    async def api_spool_restore(spool_id: int):
        s, others = await state["switcher"].set_archived(spool_id, False)
        return {"ok": True, "location": s.get("location") or "", "tdfp": await state["sync"].spool_restored(s, others)}

    @app.post("/api/spools/{spool_id}/delete", dependencies=[Depends(_json_only)])
    async def api_spool_delete(spool_id: int):
        """For good, in 3DFP first: if 3DFP refuses, the spool stays in both."""
        sm = state["sm"]
        everything = await _spools() + await _archived()
        s = next((x for x in everything if x["id"] == spool_id), None)
        if not s:
            raise HTTPException(404, f"spool {spool_id} not found")
        try:
            tdfp = await state["sync"].delete_in_3dfp(s, everything)
        except (TdfpError, httpx.HTTPError) as exc:
            raise HTTPException(502, f"3DFP didn't delete it, so nothing was changed: {exc}")
        try:
            await sm.delete(spool_id)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman didn't delete it{' (' + tdfp + ')' if tdfp else ''}: {error_text(exc)}")
        if slot := state["slotmap"].resolve(s.get("location")):
            await state["switcher"]._resync({slot})
        return {"ok": True, "tdfp": tdfp}

    # ---- 3DFP sync / link wizard ----------------------------------------------------
    def _need_sync():
        if not state["sync"].enabled:
            raise HTTPException(400, "TDFP_API_KEY is not set")
        return state["sync"]

    @app.get("/api/sync")
    async def api_sync_status():
        return state["sync"].status()

    @app.post("/api/sync/poll")
    async def api_sync_poll():
        sync = _need_sync()
        await sync.poll()
        return sync.status()

    @app.get("/api/link/candidates")
    async def api_link_candidates():
        sync = _need_sync()
        try:
            return await sync.candidates()
        except TdfpError as exc:
            raise HTTPException(502, str(exc))

    @app.post("/api/link/apply")
    async def api_link_apply(req: LinkReq):
        sync = _need_sync()
        return await sync.apply_links([p.model_dump() for p in req.pairs], req.create)

    @app.post("/api/link/delete", dependencies=[Depends(_json_only)])
    async def api_link_delete(req: CodeReq):
        """A 3DFP spool whose Spoolman spool was deleted in Spoolman: delete it in 3DFP too."""
        try:
            await _need_sync().delete_gone(req.code)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        except (TdfpError, httpx.HTTPError) as exc:
            raise HTTPException(502, f"Not deleted: {exc}")
        return {"ok": True}

    @app.get("/link")
    async def link_page():
        return _page("link.html")

    @app.get("/api/history")
    async def api_history():
        return state["switcher"].history.recent(20)

    # ---- Labels -------------------------------------------------------------------
    def _base(request: Request) -> str:
        return settings.public_url or str(request.base_url).rstrip("/")

    def _items(request: Request):
        base = _base(request)
        for p in settings.printers:
            for i in range(len(p.labels())):
                yield p, i, f"{base}/s/{p.slot_key(i)}", p.location(i, settings.location_format)

    @app.get("/labels", response_class=HTMLResponse)
    async def labels_sheet(request: Request):
        groups = [(p.name, _pkey(p), [(p.slot_key(i), f"{p.label} {p.labels()[i]}") for i in range(len(p.labels()))])
                  for p in settings.printers]
        return labels.sheet_html(groups, warn_url=not settings.public_url)

    def _pkey(p) -> str:
        return p.alias.replace(" ", "")

    def _img(request: Request, p, i):
        return labels.thermal_image(f"{_base(request)}/s/{p.slot_key(i)}", p.label, p.label_text(i))

    def _pdf(data: bytes, filename: str, download: bool = True) -> Response:
        disp = "attachment" if download else "inline"
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f'{disp}; filename="{filename}"'})

    @app.get("/labels.pdf")
    async def labels_pdf_all(request: Request):
        imgs = [_img(request, p, i) for p in settings.printers for i in range(len(p.labels()))]
        return _pdf(labels.labels_pdf(imgs), "SpoolSwitch-slot-labels.pdf")

    def _printer(pkey: str):
        from .config import norm
        p = next((x for x in settings.printers if norm(pkey) in {norm(n) for n in x.names()}), None)
        if not p:
            raise HTTPException(404, "unknown printer")
        return p

    @app.get("/labels/printer/{pkey}.pdf")
    async def labels_pdf_printer(request: Request, pkey: str):
        p = _printer(pkey)
        imgs = [_img(request, p, i) for i in range(len(p.labels()))]
        return _pdf(labels.labels_pdf(imgs), f"SpoolSwitch-{_pkey(p)}-labels.pdf")

    def _slot_aml(request: Request, p, i) -> bytes:
        """A slot label as a Labelife .aml: the same 40 x 30 mm thermal image, in one page."""
        url = f"{_base(request)}/s/{p.slot_key(i)}"
        return spool_labels.aml_bytes(labels.label_thermal(url, p.label, p.label_text(i)),
                                      f"SpoolSwitch {p.slot_key(i)}", 40, 30)

    def _zip(files: list[tuple[str, bytes]], filename: str) -> Response:
        import io, zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in files:
                z.writestr(name, data)
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.get("/labels/printer/{pkey}.aml.zip")
    async def labels_aml_printer(request: Request, pkey: str):
        p = _printer(pkey)
        return _zip([(f"SpoolSwitch-{p.slot_key(i)}.aml", _slot_aml(request, p, i)) for i in range(len(p.labels()))],
                    f"SpoolSwitch-{_pkey(p)}-labels-aml.zip")

    @app.get("/labels.aml.zip")
    async def labels_aml_all(request: Request):
        return _zip([(f"SpoolSwitch-{p.slot_key(i)}.aml", _slot_aml(request, p, i))
                     for p in settings.printers for i in range(len(p.labels()))], "SpoolSwitch-slot-labels-aml.zip")

    @app.get("/labels.zip")
    async def labels_zip(request: Request):
        return _zip([(f"SpoolSwitch-{p.slot_key(i)}.png", labels.label_thermal(url, p.label, p.label_text(i)))
                     for p, i, url, _ in _items(request)], "SpoolSwitch-slot-labels.zip")

    # ---- Spool labels -------------------------------------------------------------
    LABEL_TYPES = {"png": "image/png", "aml": "application/aml", "pdf": "application/pdf"}
    BULK_MAX = 300

    def _spool_label(s: dict, links: dict[int, str]) -> dict:
        """What goes on the label. For a spool linked to 3DFP, 3DFP says where the type ends and the color begins."""
        t = state["sync"].db.cache_get(links[s["id"]]) if s["id"] in links else None
        return spool_labels.from_spool(s, (t or {}).get("color") or "")

    def _link_codes(spools: list[dict]) -> dict[int, str]:
        return {s["id"]: code for code, s in state["sync"].links(spools).items()}

    async def _labels_for(ids: list[int], size: str) -> list[tuple[str, object]]:
        """(file name, picture) per spool, in the order asked for."""
        if size not in spool_labels.SIZES:
            raise HTTPException(400, "size is " + " or ".join(spool_labels.SIZES))
        spools = await _spools()
        by_id, links, out = {s["id"]: s for s in spools}, _link_codes(spools), []
        for i in ids:
            if i not in by_id:
                raise HTTPException(404, f"spool {i} not found (archived?)")
            label = _spool_label(by_id[i], links)
            logo = await state["logos"].get(label["brand"])
            img = await asyncio.to_thread(spool_labels.render, label, size, logo)
            out.append((spool_labels.file_name(i, label, size), img))
        return out

    def _label_bytes(img, name: str, size: str, ext: str) -> bytes:
        w, h = spool_labels.SIZES[size]
        if ext == "pdf":
            return labels.labels_pdf([img.convert("1")], w, h)
        png = spool_labels.png_bytes(img)
        return png if ext == "png" else spool_labels.aml_bytes(png, name, w, h)

    @app.get("/labels/spools")
    async def spool_labels_page():
        return _page("spool-labels.html")

    @app.get("/api/labels/spools")
    async def api_spool_labels():
        """Active spools, newest first, with what their label says and what it lacks."""
        spools = await _spools()
        links = _link_codes(spools)
        rows = [(s, _spool_label(s, links)) for s in spools]
        brands = sorted({lb["brand"] for _, lb in rows})
        logos = dict(zip(brands, await asyncio.gather(*(state["logos"].get(b) for b in brands))))
        rows.sort(key=lambda r: -r[0]["id"])
        return {"sizes": list(spool_labels.SIZES), "bulk_max": BULK_MAX, "spools": [
            {**summarize(s), "brand": lb["brand"], "type": lb["material"], "name": lb["name"],
             "notes": spool_labels.notes(lb, logos[lb["brand"]] is not None)} for s, lb in rows]}

    @app.get("/api/logos")
    async def api_logos():
        """Every brand among the active spools, whether its labels have a logo, missing ones first."""
        spools = await _spools()
        links = _link_codes(spools)
        count: dict[str, int] = {}
        for s in spools:
            b = _spool_label(s, links)["brand"]
            if b:
                count[b] = count.get(b, 0) + 1
        brands = sorted(count, key=str.lower)
        got = await asyncio.gather(*(state["logos"].get(b) for b in brands))
        folder = state["logos"].folder
        rows = [{"brand": b, "slug": spool_labels.logo_slug(b), "spools": count[b], "has": g is not None,
                 "own": (folder / f"{spool_labels.logo_slug(b)}.png").exists()} for b, g in zip(brands, got)]
        rows.sort(key=lambda r: (r["has"], r["brand"].lower()))
        return {"brands": rows, "width": spool_labels.LOGO_WIDTH}

    @app.get("/api/logos/{slug}.png")
    async def api_logo_file(slug: str):
        p = state["logos"].path(slug)
        if not p:
            raise HTTPException(404, "no logo")
        return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-cache"})

    @app.post("/api/logos")
    async def api_logo_upload(request: Request, brand: str):
        """The picture is the request body (any format Pillow reads). Cleaned to black on transparent, 400 px."""
        data = await request.body()
        try:
            path = await asyncio.to_thread(state["logos"].put, brand, data)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True, "slug": path.stem}

    @app.delete("/api/logos")
    async def api_logo_remove(brand: str):
        return {"ok": state["logos"].remove(brand)}

    @app.get("/labels/spool/{spool_id}.{ext}")
    async def spool_label_one(spool_id: int, ext: str, size: str = "40x30", download: bool = False):
        if ext not in LABEL_TYPES:
            raise HTTPException(404, "png, aml or pdf")
        [(name, img)] = await _labels_for([spool_id], size)
        data = await asyncio.to_thread(_label_bytes, img, name, size, ext)
        disp = "attachment" if download or ext == "aml" else "inline"
        return Response(data, media_type=LABEL_TYPES[ext],
                        headers={"Content-Disposition": f'{disp}; filename="{name}.{ext}"', "Cache-Control": "no-store"})

    @app.get("/labels/spools.{ext}")
    async def spool_labels_bulk(ext: str, ids: str, size: str = "40x30", format: str = "aml"):
        """Several labels: spools.pdf (one label per page) or spools.zip (one .aml or .png per label)."""
        try:
            wanted = list(dict.fromkeys(int(i) for i in ids.split(",") if i.strip()))
        except ValueError:
            raise HTTPException(400, "ids are spool numbers, separated by commas")
        if ext not in ("pdf", "zip") or format not in ("aml", "png"):
            raise HTTPException(404, "spools.pdf, or spools.zip with format aml or png")
        if not 0 < len(wanted) <= BULK_MAX:
            raise HTTPException(400, f"pick 1 to {BULK_MAX} spools")
        found = await _labels_for(wanted, size)

        def build() -> bytes:
            if ext == "pdf":
                return labels.labels_pdf([img.convert("1") for _, img in found], *spool_labels.SIZES[size])
            import io, zipfile
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for name, img in found:
                    z.writestr(f"{name}.{format}", _label_bytes(img, name, size, format))
            return buf.getvalue()
        return Response(await asyncio.to_thread(build), media_type=f"application/{ext}", headers={
            "Content-Disposition": f'attachment; filename="SpoolSwitch-spool-labels-{size}.{ext}"'})

    # ---- Filament temperatures (from 3DFP) ------------------------------------------
    @app.get("/api/temps")
    async def api_temps():
        try:
            return await state["temps"].status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")

    @app.post("/api/temps/look-up")
    async def api_temps_look_up():
        _need_sync()
        await state["temps"].look_up()
        return await api_temps()

    @app.post("/api/temps/write")
    async def api_temps_write():
        try:
            return await state["temps"].write()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")

    # ---- Missing colors of multicolor filaments (from 3DFP) ----------------------------
    @app.get("/api/colors")
    async def api_colors():
        try:
            return await state["colors"].status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")

    @app.post("/api/colors/look-up")
    async def api_colors_look_up():
        _need_sync()
        await state["colors"].look_up()
        return await api_colors()

    @app.post("/api/colors/write")
    async def api_colors_write():
        try:
            return await state["colors"].write()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")

    # ---- Spools without a price -----------------------------------------------------
    @app.get("/api/prices")
    async def api_prices():
        return {"default": settings.default_spool_price,
                "missing": [{"id": s["id"], "label": f"#{s['id']} {spool_label(s)}"} for s in await _spools() if lacks_price(s)]}

    @app.post("/api/prices/fill")
    async def api_prices_fill():
        """Give every active spool without a price the default one. Prices already there are left alone."""
        if settings.default_spool_price is None:
            raise HTTPException(400, "DEFAULT_SPOOL_PRICE is not set")
        written, errors = 0, []
        for s in await _spools():
            if lacks_price(s):
                try:
                    await state["sm"].patch(s["id"], {"price": settings.default_spool_price})
                    written += 1
                except httpx.HTTPError as exc:
                    errors.append(f"#{s['id']}: {error_text(exc)}")
        log.info("price %s set on %d spools", settings.default_spool_price, written)
        return {"written": written, "errors": errors}

    @app.get("/labels/{key}.{ext}")
    async def label_one(request: Request, key: str, ext: str, download: bool = False):
        slot = state["slotmap"].resolve(key)
        if not slot or ext not in ("svg", "png", "pdf", "aml"):
            raise HTTPException(404, "unknown slot or format")
        p = state["slotmap"].printer(slot[0])
        url = f"{_base(request)}/s/{p.slot_key(slot[1])}"
        title = p.location(slot[1], settings.location_format)
        if ext == "svg":
            return Response(labels.label_svg(url, title, "SpoolSwitch"), media_type="image/svg+xml")
        if ext == "aml":
            return Response(_slot_aml(request, p, slot[1]), media_type="application/aml",
                            headers={"Content-Disposition": f'attachment; filename="SpoolSwitch-{p.slot_key(slot[1])}.aml"'})
        if ext == "pdf":
            return _pdf(labels.labels_pdf([_img(request, p, slot[1])]), f"SpoolSwitch-{p.slot_key(slot[1])}.pdf", download)
        headers = {"Content-Disposition": f'attachment; filename="SpoolSwitch-{p.slot_key(slot[1])}.png"'} if download else {}
        return Response(labels.label_thermal(url, p.label, p.label_text(slot[1])), media_type="image/png", headers=headers)

    # ---- QIDI Box tags ------------------------------------------------------------
    QIDI_LIST = {"materials": qidi_tags.MATERIALS, "colors": qidi_tags.COLORS, "vendors": qidi_tags.VENDORS, "codes": qidi_tags.CODES}

    def _written(s: dict) -> str:
        return (extra_value(s, qidi_tags.EXTRA_KEY) or "").upper()

    @app.get("/tags")
    async def tags_page():
        return _page("tags.html")

    @app.get("/api/tags")
    async def api_tags():
        """Every active spool with the tag bytes suggested for it, in both formats, plus the printer's numbers for the pickers."""
        spools = await _spools()
        links = _link_codes(spools)
        rows = []
        for s in sorted(spools, key=lambda s: -s["id"]):
            t = state["sync"].db.cache_get(links[s["id"]]) if s["id"] in links else None
            tag = qidi_tags.suggest(s, tdfp_color=(t or {}).get("color") or "")
            lb = _spool_label(s, links)
            rows.append({**summarize(s), "brand": lb["brand"], "type": lb["material"], "name": lb["name"],
                         "written": _written(s), "state": qidi_tags.state(_written(s), tag), "tag": tag})
        return {"cfg": QIDI_LIST, "spools": rows}

    def _bytes(value: str) -> str:
        if not re.fullmatch(r"(?:[0-9A-Fa-f]{6}){1,5}", value) or not qidi_tags.readable(value):
            raise HTTPException(400, "the printer can't read a tag with these numbers")
        return value.upper()

    @app.get("/tags/spool/{spool_id}.mct")
    async def tags_mct(spool_id: int, value: str):
        """MIFARE Classic Tool dump of a blank tag with this spool's bytes in block 4."""
        value = _bytes(value)
        return Response(qidi_tags.mct_dump(value), media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="spool-{spool_id}-{value}.mct"'})

    @app.post("/api/tags/{spool_id}/written")
    async def api_tags_written(spool_id: int, body: TagBytes):
        """Remember in Spoolman (extra field qidi_tag) which bytes were written to a spool's tag."""
        value = _bytes(body.value)
        try:
            await state["sm"].ensure_text_field(qidi_tags.EXTRA_KEY, "QIDI tag")
            await state["sm"].set_extra_text(spool_id, qidi_tags.EXTRA_KEY, value)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")
        return {"written": value}

    # ---- RFID tab (the Android app reads and writes the tag; this says what goes on it) ----
    @app.get("/rfid")
    async def rfid_page():
        return _page("rfid.html")

    def _tags(s: dict) -> dict[str, str]:
        """The tags on a spool: serial number -> qidi, creality or "" (1.7.0 didn't note which)."""
        parts = [t.partition(":") for t in (extra_value(s, creality_tags.UID_KEY) or "").split(",") if t]
        return {u.upper(): k for u, _, k in parts}

    def _uid(text: str) -> str:
        uid = text.strip().upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}){4,10}", uid):
            raise HTTPException(400, "not a tag number")
        return uid

    @app.get("/api/rfid")
    async def api_rfid(archived: bool = False):
        """Every active spool (or every archived one) with what its box shows, and what a QIDI and a Creality tag for it should hold."""
        spools = await (_archived() if archived else _spools())
        links = _link_codes(spools)
        same = Counter((s.get("filament") or {}).get("id") for s in spools)
        rows = []
        for s in spools:
            t = state["sync"].db.cache_get(links[s["id"]]) if s["id"] in links else None
            lb = _spool_label(s, links)
            slot = state["slotmap"].resolve(s.get("location"))
            kind = state["slotmap"].printer(slot[0]).type if slot else None
            info = dict(lb["rows"])
            qidi = qidi_tags.suggest(s, tdfp_color=(t or {}).get("color") or "")
            rows.append({**summarize(s), "brand": lb["brand"], "type": lb["material"], "name": lb["name"],
                         "code": links.get(s["id"]) or extra_value(s, settings.link_field) or "", "archived": archived,
                         "same_filament": same[fid] - 1 if (fid := (s.get("filament") or {}).get("id")) else 0,
                         "nozzle": info.get("Nozzle", ""), "bed": info.get("Bed", ""), "printer": kind, "tags": _tags(s),
                         "qidi_written": _written(s), "qidi_state": qidi_tags.state(_written(s), qidi),
                         "creality_written": extra_value(s, creality_tags.EXTRA_KEY) or "",
                         "qidi": qidi, "creality": creality_tags.suggest(s, qidi_tags.tag_color(s))})
        rows.sort(key=lambda r: r["label"].lower())
        return {"spools": rows, "creality_materials": creality_tags.MATERIALS,
                "cfg": QIDI_LIST}

    MARKS = {"qidi": (qidi_tags.EXTRA_KEY, "QIDI tag"), "creality": (creality_tags.EXTRA_KEY, "Creality tag")}

    def _tag_fields(s: dict, tags: dict[str, str], was: str | None) -> dict[str, str]:
        """The spool's fields once its tags are `tags`. was: what the changed tag held before ("" unknown, None: it is
        new here). A tag holds one kind at a time, so a "written" mark goes when no tag of the spool can hold it anymore."""
        fields = {creality_tags.UID_KEY: ",".join(f"{u}:{k}" if k else u for u, k in tags.items())}
        for kind, (key, _) in MARKS.items():
            if was is not None and was in ("", kind) and extra_value(s, key) and not {"", kind} & set(tags.values()):
                fields[key] = ""
        return fields

    async def _set_uid(uid: str, spool_id: int | None, kind: str = "", extra: dict[str, str] | None = None) -> None:
        """A tag belongs to one spool: give it to spool_id (None: to no spool) and take it from any other."""
        sm, spools = state["sm"], await _spools()
        if spool_id is not None and not any(s["id"] == spool_id for s in spools):
            raise HTTPException(404, f"spool {spool_id} not found (archived?)")
        try:
            await sm.ensure_text_field(creality_tags.UID_KEY, "Tag number")
            for s in spools:
                have = _tags(s)
                if s["id"] == spool_id:
                    fields = {**_tag_fields(s, {**have, uid: kind or have.get(uid, "")}, have.get(uid)), **(extra or {})}
                elif uid in have:
                    fields = _tag_fields(s, {u: k for u, k in have.items() if u != uid}, have[uid])
                else:
                    continue
                await sm.patch(s["id"], {"extra": {k: json.dumps(v) for k, v in fields.items()}})
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")

    async def _mark(kind: str, value: str) -> dict[str, str]:
        """The spool field that says what was written, once checked and registered."""
        if not (kind == "qidi" and (re.fullmatch(r"[0-9A-Fa-f]{6}", value) or qidi_tags.exact_parts(value)) or kind == "creality" and value in creality_tags.MATERIALS):
            raise HTTPException(400, "not something a tag can hold")
        try:
            await state["sm"].ensure_text_field(*MARKS[kind])
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")
        return {MARKS[kind][0]: value.upper()}

    @app.post("/api/rfid/{spool_id}/written")
    async def api_rfid_written(spool_id: int, body: TagWritten):
        uid = _uid(body.uid)
        color = body.color.upper()
        if color and not re.fullmatch(r"[0-9A-F]{6}", color):
            raise HTTPException(400, "not a color")
        extra = await _mark(body.kind, body.value)
        if color:
            try:
                await state["sm"].ensure_text_field(qidi_tags.COLOR_KEY, "Color on the tag")
            except httpx.HTTPError as exc:
                raise HTTPException(502, f"Spoolman: {error_text(exc)}")
            extra[qidi_tags.COLOR_KEY] = color
        await _set_uid(uid, spool_id, body.kind, extra)
        return {"written": body.value.upper()}

    @app.post("/api/rfid/{spool_id}/tag")
    async def api_rfid_tag(spool_id: int, body: TagUid):
        """Remember that this tag, just read, is on this spool, and what it holds."""
        uid = _uid(body.uid)
        extra = await _mark(body.kind, body.value) if body.value else {}
        await _set_uid(uid, spool_id, body.kind if extra else "", extra)
        return {"ok": True}

    @app.post("/api/rfid/formatted")
    async def api_rfid_formatted(body: TagUid):
        await _set_uid(_uid(body.uid), None)
        return {"ok": True}

    # ---- Measured color and TD (the page reads the sensor; this only saves) ----------------
    @app.get("/measure")
    async def measure_page():
        return _page("measure.html")

    @app.get("/api/measure")
    async def api_measure():
        try:
            return {"filaments": await state["measure"].rows()}
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman unreachable: {exc}")

    @app.post("/api/measure", dependencies=[Depends(_json_only)])
    async def api_measure_save(body: Measured):
        values = body.model_dump(exclude_unset=True)
        try:
            return {"before": await state["measure"].save(values.pop("id"), values)}
        except LookupError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Spoolman: {error_text(exc)}")

    # ---- UI -----------------------------------------------------------------------
    @app.get("/favicon.ico")
    async def favicon():
        return FileResponse(STATIC / "icons" / "favicon.ico")

    @app.get("/")
    @app.get("/s/{key}")
    async def index(key: str = ""):
        return _page("index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def run() -> None:  # pragma: no cover
    import uvicorn

    s = load_settings()
    uvicorn.run(create_app(s), host="0.0.0.0", port=s.web_port, log_level=s.log_level)


if __name__ == "__main__":  # pragma: no cover
    run()
