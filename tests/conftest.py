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
                return httpx.Response(200, json=[s for s in self.spools.values() if not s["archived"]])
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
            m = re.fullmatch(r"/api/v1/field/spool/(\w+)", path)
            if m and req.method == "POST":
                if m.group(1) in self.fields:
                    return httpx.Response(409, json={"message": "exists"})
                self.fields[m.group(1)] = json.loads(req.content)
                return httpx.Response(200, json={})
            return httpx.Response(404)
        mr = self.mr.get(u.host)
        if not mr:
            raise httpx.ConnectError("no route")
        if not mr["up"]:
            raise httpx.ConnectError("printer off")
        if path == "/server/spoolman/status":
            return httpx.Response(200, json={"result": {"spoolman_connected": mr["connected"]}})
        if path == "/printer/objects/query":
            if "box_extras" in u.params:
                return httpx.Response(200, json={"result": {"status": {"box_extras": {"loaded_slot": mr["loaded"]}}}})
            if "box" in u.params:
                return httpx.Response(200, json={"result": {"status": {"box": {
                    "T1": {"filament": mr["loaded"]}, "state": "ok"}}}})
        if path == "/server/spoolman/spool_id" and req.method == "POST":
            mr["posted"].append(json.loads(req.content)["spool_id"])
            return httpx.Response(200, json={"result": {}})
        return httpx.Response(404)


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
