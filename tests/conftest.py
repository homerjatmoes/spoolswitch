"""Fake Spoolman + Moonraker servers behind httpx.MockTransport."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from app.config import Printer, Settings
from app.main import create_app

SM = "http://spoolman.test:8000"


def mk_spool(i, vendor, material, name, color, loc="", remaining=800.0, extra=None):
    return {"id": i, "archived": False, "location": loc, "remaining_weight": remaining,
            "extra": extra or {},
            "filament": {"name": name, "material": material, "color_hex": color,
                         "vendor": {"name": vendor}}}


def more(mr):
    """The toolhead's filament sensor and the print."""
    return {**{f"filament_switch_sensor {n}": {"filament_detected": mr.get("filament", True)} for n in ("filament_switch_sensor", "filament_sensor")},
            "print_stats": {"state": mr.get("state", "standby"), "filename": mr.get("file", "a.gcode"), "total_duration": mr.get("took", 5)}}


class World:
    def __init__(self):
        self.spools = {
            1: mk_spool(1, "Polymaker", "PETG", "Black", "000000", "Q2 1"),
            2: mk_spool(2, "Polymaker", "PETG", "White", "FFFFFF", "Q2 2"),
            3: mk_spool(3, "eSun", "PLA", "Red", "FF0000", "Shelf"),
            4: mk_spool(4, "eSun", "PLA", "Blue", "0000FF", "Den C"),
            5: mk_spool(5, "Polymaker", "ABS", "Gray", "888888", "Drawer 2"),
            6: mk_spool(6, "Old", "PLA", "Archived", "123456", "Shelf"),
        }
        self.spools[6]["archived"] = True
        self.fields = {}
        self.filament_fields = {}
        self.logos = {}          # brand slug -> PNG bytes
        self.logo_asks = []
        self.vendors = {1: {"id": 1, "name": "Polymaker"}, 2: {"id": 2, "name": "eSun"}}
        self.filaments = {}
        self.tdfp = Fake3DFP()
        # host -> state
        self.mr = {
            "10.0.0.1": {"connected": True, "loaded": "slot0", "posted": [], "up": True},   # Q2 (qidi)
            "10.0.0.3": {"connected": True, "loaded": "C", "posted": [], "up": True},       # Den (creality)
        }
        self.sm_down = False

    def handler(self, req: httpx.Request) -> httpx.Response:
        u = req.url
        path = u.path
        if u.host == "spoolman.test":
            if self.sm_down:
                raise httpx.ConnectError("down")
            if path == "/api/v1/spool" and req.method == "GET":
                if u.params.get("allow_archived") == "true":
                    return httpx.Response(200, json=list(self.spools.values()))
                return httpx.Response(200, json=[s for s in self.spools.values() if not s["archived"]])
            if path == "/api/v1/spool" and req.method == "POST":
                b = json.loads(req.content)
                f = self.filaments[b["filament_id"]]
                i = max(self.spools) + 1
                self.spools[i] = {"id": i, "archived": False, "location": b.get("location", ""),
                                  "remaining_weight": b.get("remaining_weight"), "initial_weight": b.get("initial_weight"), "extra": b.get("extra", {}),
                                  "filament": {**f, "vendor": self.vendors[f["vendor_id"]]}}
                return httpx.Response(200, json=self.spools[i])
            if path == "/api/v1/vendor":
                if req.method == "GET":
                    return httpx.Response(200, json=list(self.vendors.values()))
                i = max(self.vendors) + 1
                self.vendors[i] = {"id": i, **json.loads(req.content)}
                return httpx.Response(200, json=self.vendors[i])
            if path == "/api/v1/filament":
                if req.method == "GET":
                    return httpx.Response(200, json=[{**f, "vendor": self.vendors[f["vendor_id"]]} for f in self.filaments.values()])
                b = json.loads(req.content)
                bad = lambda field, msg: httpx.Response(422, json={"detail": [
                    {"loc": ["body", field], "msg": msg, "input": b.get(field)}]})
                # Spoolman 0.27.1's own checks
                if len(b.get("name") or "") > 64:
                    return bad("name", "String should have at most 64 characters")
                if b.get("color_hex") and not re.fullmatch(r"#?([0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})", b["color_hex"]):
                    return bad("color_hex", "Value error, Invalid character in color code.")
                if b.get("color_hex") and b.get("multi_color_hexes"):
                    return bad("color_hex", "Value error, Cannot specify both")
                if bool(b.get("multi_color_hexes")) != bool(b.get("multi_color_direction")):
                    return bad("multi_color_direction", "Value error, direction and colors go together")
                i = len(self.filaments) + 1
                self.filaments[i] = {"id": i, **json.loads(req.content)}
                return httpx.Response(200, json=self.filaments[i])
            m = re.fullmatch(r"/api/v1/spool/(\d+)", path)
            if m and req.method == "PATCH":
                s = self.spools[int(m.group(1))]
                body = json.loads(req.content)
                for k, v in body.items():
                    if k == "extra":
                        s["extra"].update(v)
                    else:
                        s[k] = v
                return httpx.Response(200, json=s)
            if m and req.method == "DELETE":
                return httpx.Response(200, json={}) if self.spools.pop(int(m.group(1)), None) else httpx.Response(404)
            m = re.fullmatch(r"/api/v1/filament/(\d+)", path)
            if m and req.method == "PATCH":
                hits = [s["filament"] for s in self.spools.values() if s["filament"].get("id") == int(m.group(1))]
                if int(m.group(1)) in self.filaments:
                    hits.append(self.filaments[int(m.group(1))])
                body = json.loads(req.content)
                extra = body.pop("extra", None) or {}
                if set(extra) - set(self.filament_fields):      # Spoolman refuses extra fields it doesn't know
                    return httpx.Response(400, json={"message": "Unknown extra field"})
                for f in hits:           # it merges them by key, and null empties one
                    f.update(body)
                    if extra:
                        f["extra"] = {k: v for k, v in {**(f.get("extra") or {}), **extra}.items() if v is not None}
                return httpx.Response(200, json=hits[0]) if hits else httpx.Response(404)
            if path == "/api/v1/field/filament":
                return httpx.Response(200, json=[{"key": k, **v} for k, v in self.filament_fields.items()])
            m = re.fullmatch(r"/api/v1/field/filament/(\w+)", path)
            if m and req.method == "POST":
                self.filament_fields[m.group(1)] = json.loads(req.content)
                return httpx.Response(200, json=[])
            m = re.fullmatch(r"/api/v1/field/spool/(\w+)", path)
            if m and req.method == "POST":
                if m.group(1) in self.fields:
                    return httpx.Response(409, json={"message": "exists"})
                self.fields[m.group(1)] = json.loads(req.content)
                return httpx.Response(200, json={})
            return httpx.Response(404)
        if u.host == "3dfilamentprofiles.com":
            return self.tdfp.handle(req)
        if u.host == "raw.githubusercontent.com":
            slug = path.split("/")[-1].removesuffix(".png")
            self.logo_asks.append(slug)
            return httpx.Response(200, content=self.logos[slug]) if slug in self.logos else httpx.Response(404)
        mr = self.mr.get(u.host)
        if not mr:
            raise httpx.ConnectError("no route")
        if not mr["up"]:
            raise httpx.ConnectError("printer off")
        if path == "/server/spoolman/status":
            return httpx.Response(200, json={"result": {"spoolman_connected": mr["connected"]}})
        if path == "/printer/objects/query":
            if "box_extras" in u.params:
                return httpx.Response(200, json={"result": {"status": {"box_extras": {"loaded_slot": mr["loaded"]}, **more(mr)}}})
            if "box" in u.params:
                return httpx.Response(200, json={"result": {"status": {"box": {
                    "T1": {"filament": mr["loaded"]}, "state": "ok"}, **more(mr)}}})
        if path == "/server/spoolman/spool_id" and req.method == "POST":
            mr["posted"].append(json.loads(req.content)["spool_id"])
            return httpx.Response(200, json={"result": {}})
        return httpx.Response(404)


class Fake3DFP:
    """Follows https://3dfilamentprofiles.com/docs/api: data/deleted/as_of, ordered bulk PATCH with
    per-item errors, 422 invalid_location, 409 location_conflict for an occupied slot."""
    KEY = "3dfp_test"

    def __init__(self):
        self.clock = 0
        self.spools: dict[str, dict] = {}
        self.deleted: list[tuple[str, str]] = []
        # AMS-style printer slots like the user's 3DFP, plus one ordinary location
        self.slot_locations = {f"q2 ams slot {n}" for n in range(1, 5)} | \
                              {f"sparkx i7 -den cfs lite slot {n}" for n in range(1, 5)}
        self.locations = self.slot_locations | {"drawer 2"}
        self.calls = []
        self.filaments = {}      # number -> details
        self.used_up = False
        self.refuse_delete = False

    def now(self):
        self.clock += 1
        return f"2026-12-19T00:00:{self.clock:05d}Z"

    def add(self, code, brand, material, color, rgb, remaining=750, location=None, external_id=None, mtype="Basic"):
        self.spools[code] = {"short_code": code, "brand": brand, "material": material, "material_type": mtype,
                             "color": color, "rgb": rgb, "location": location or "Shelf", "location_code": "LOC" + code[:4], "remaining_grams": remaining,
                             "external_id": external_id, "other_tag_ids": [], "filament_id": 100,
                             "updated_at": self.now()}

    def touch(self, code, **kw):
        self.spools[code].update(kw, updated_at=self.now())

    def delete(self, code):
        del self.spools[code]
        self.deleted.append((code, self.now()))

    def handle(self, req):
        path = req.url.path.removeprefix("/api/v1")
        self.calls.append((req.method, path))
        if req.headers.get("authorization") != f"Bearer {self.KEY}":
            return httpx.Response(401, json={"error": {"code": "invalid_key", "message": "bad key"}})
        if path == "/my/spools" and req.method == "GET":
            since = req.url.params.get("updated_since")
            data = [s for s in self.spools.values() if not since or s["updated_at"] > since]
            body = {"data": data, "as_of": self.now()}
            if since:
                body["deleted"] = [c for c, t in self.deleted if t > since]
            return httpx.Response(200, json=body)
        if path.startswith("/my/spools/") and req.method == "GET":
            s = self.spools.get(path.split("/")[-1])   # codes are case-sensitive
            return httpx.Response(200, json={"data": s}) if s else httpx.Response(404, json={"error": {"code": "not_found"}})
        if path.startswith("/my/spools/") and req.method == "DELETE":
            if self.refuse_delete:
                return httpx.Response(403, json={"error": {"code": "forbidden", "message": "read only key"}})
            code = path.split("/")[-1]
            if code not in self.spools:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            self.delete(code)
            return httpx.Response(204)
        if path.startswith("/filaments/"):
            if self.used_up:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"code": "rate_limited"}})
            f = self.filaments.get(path.split("/")[-1])
            return httpx.Response(200, json={"data": f}) if f else httpx.Response(404, json={"error": {"code": "not_found"}})
        if path == "/my/spools" and req.method == "PATCH":
            body = json.loads(req.content)
            body = body if isinstance(body, list) else [body]
            assert len(body) <= 50
            out = []
            for u in body:
                out.append(self._apply(u))
            return httpx.Response(200, json={"data": out})
        return httpx.Response(404, json={"error": {"code": "not_found"}})

    def _apply(self, u):
        s = self.spools.get(u["short_code"])
        if not s:
            return {"short_code": u["short_code"], "error": {"code": "not_found"}}
        if "location" in u:
            loc = u["location"]
            if loc is not None:
                key = loc.strip().lower()
                if key not in self.locations:
                    return {"short_code": s["short_code"], "error": {"code": "invalid_location", "message": loc}}
                occ = next((o for o in self.spools.values()
                            if o is not s and (o["location"] or "").lower() == key), None)
                if key in self.slot_locations and occ:
                    # 3DFP 2.379 names the spool that's already there
                    return {"short_code": s["short_code"], "error": {
                        "code": "location_conflict", "message": f"{loc} already holds {occ['short_code']}",
                        "spool": {"short_code": occ["short_code"], "location": occ["location"]}}}
            s["location"] = loc if loc is not None else "Shelf"
        for k in ("remaining_grams", "external_id"):
            if k in u:
                s[k] = u[k]
        s["updated_at"] = self.now()
        return {"short_code": s["short_code"], "remaining_grams": s["remaining_grams"], "location": s["location"]}


@pytest.fixture
def world():
    return World()


@pytest.fixture
def printers():
    return [
        Printer(name="QIDI Q2", alias="Q2", host="10.0.0.1", type="qidi", aliases=["Q2"]),
        Printer(name="SPARKX Den", alias="Den", host="10.0.0.3", type="creality"),
    ]


@pytest.fixture
def settings(tmp_path, printers):
    return Settings(spoolman_url=SM, data_dir=Path(tmp_path), watcher_enabled=False,
                    printers=printers, public_url="https://spools.test", park_location="Shelf")


@pytest.fixture
def http(world):
    return httpx.AsyncClient(transport=httpx.MockTransport(world.handler))


@pytest.fixture
def client(settings, http):
    from fastapi.testclient import TestClient
    with TestClient(create_app(settings, http)) as c:
        yield c
