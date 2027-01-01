"""RFID tab: what goes on a Creality tag, and which spool a tag belongs to. Also the multicolor fill."""
import json
import time

import pytest

from app import creality_tags as ct
from tests.conftest import mk_spool


def test_creality_text():
    t = ct.payload(44, "04001", "f3c84b", 1000)
    assert t[:48] == "AB1240276A21040010F3C84B033000004400000000000000" and t[48:] == "i7" + " " * 46
    assert ct.payload(1234567, "04001", "FFFFFF", 480)[24:34] == "0165234567"


@pytest.mark.parametrize("material,name,want", [
    ("PLA", "Red", "CR-PLA"), ("PLA", "Matte Red", "CR-PLA Matte"), ("PLA Silk", "Red", "CR-Silk"), ("PLA", "Wood", "CR-Wood"),
    ("PLA", "High Speed Red", "Hyper PLA"), ("PLA-CF", "Black", "Hyper PLA-CF"), ("PETG", "Red", "CR-PETG"), ("PETG", "Rapid Red", "Hyper PETG"),
    ("ABS", "Red", "CR-ABS"), ("ASA", "Red", "HP-ASA"), ("TPU", "95A", "Generic TPU"), ("PC", "Clear", "Generic PC"), ("PCTG", "Red", "Generic PCTG"),
    ("PET-CF", "Black", "Generic PET-CF"), ("Mystery", "Red", None)])
def test_creality_material(material, name, want):
    assert ct.MATERIALS.get(ct.pick_material(mk_spool(1, "X", material, name, "FF0000"))) == want


def test_a_tag_belongs_to_one_spool(client, world):
    extra = lambda i: {k: json.loads(v) for k, v in world.spools[i]["extra"].items()}
    r = {s["id"]: s for s in client.get("/api/rfid").json()["spools"]}
    assert r[1]["printer"] == "qidi" and r[4]["printer"] == "creality" and r[3]["printer"] is None and 6 not in r
    assert len(r[1]["qidi"]["hex"]) == 32 and len(r[4]["creality"]["text"]) == 96

    wrote = lambda i, **b: client.post(f"/api/rfid/{i}/written", json=b)
    A, B = "04A1B2C3", "0A0B0C0D"
    assert wrote(1, uid="04a1b2c3", kind="qidi", value="270202").status_code == 200
    assert extra(1) == {"tag_uid": f"{A}:qidi", "qidi_tag": "270202"}
    wrote(1, uid=A, kind="creality", value="06001")                                                   # the same tag, the other kind
    assert extra(1) == {"tag_uid": f"{A}:creality", "qidi_tag": "", "creality_tag": "06001"}
    assert client.post("/api/rfid/1/tag", json={"uid": B, "kind": "qidi", "value": "270202"}).status_code == 200     # a second tag
    assert extra(1) == {"tag_uid": f"{A}:creality,{B}:qidi", "qidi_tag": "270202", "creality_tag": "06001"}
    wrote(4, uid=A, kind="creality", value="04001")                                                   # reused for another spool
    assert extra(1) == {"tag_uid": f"{B}:qidi", "qidi_tag": "270202", "creality_tag": ""}
    assert extra(4) == {"tag_uid": f"{A}:creality", "creality_tag": "04001"}
    client.post("/api/rfid/formatted", json={"uid": A})
    assert extra(4) == {"tag_uid": "", "creality_tag": ""}

    world.spools[4]["extra"] = {"tag_uid": f'"{A}"', "qidi_tag": '"270202"', "creality_tag": '"04001"'}     # as 1.7.0 left it
    client.post("/api/rfid/4/tag", json={"uid": A, "kind": "creality", "value": "04001"})             # reading it puts it right
    assert extra(4) == {"tag_uid": f"{A}:creality", "qidi_tag": "", "creality_tag": "04001"}
    world.spools[4]["extra"] = {"qidi_tag": '"270202"'}                                               # a QIDI tag from before serial numbers
    wrote(4, uid=A, kind="creality", value="04001")
    assert extra(4)["qidi_tag"] == "270202"

    wrote(1, uid=A, kind="qidi", value="470011000000")
    assert extra(1)["qidi_tag"] == "470011000000" and wrote(1, uid=A, kind="qidi", value="470013000000").status_code == 400
    assert wrote(1, uid="nope", kind="qidi", value="270202").status_code == 400
    assert wrote(1, uid="04A1B2C3", kind="creality", value="99999").status_code == 400
    assert wrote(99, uid="04A1B2C3", kind="creality", value="04001").status_code == 404
    assert client.get("/rfid").status_code == 200


def test_one_color_of_several(client, world):
    from app.qidi_tags import tag_color
    s = world.spools[1]
    s["filament"].update(color_hex=None, multi_color_hexes="000000,2850FF,FE98FE")
    row = lambda: next(r for r in client.get("/api/rfid").json()["spools"] if r["id"] == 1)
    r = row()
    assert r["creality"]["color"] == "2850FF" == r["qidi"]["color_rgb"] and r["creality"]["text"][18:24] == "2850FF"      # not the black
    assert r["qidi"]["choices"] == {"000000": 2, "2850FF": 6, "FE98FE": 7}
    s["extra"]["qidi_tag"] = '"270202"'                                    # a tag already written in black stays right
    assert row()["qidi"]["hex"][2:4] == "02" and row()["creality"]["color"] == "000000"
    s["extra"]["qidi_tag"] = '"470011FE98FE"'
    assert row()["creality"]["color"] == "FE98FE" and row()["qidi_state"] == "ok"
    b = {"uid": "04A1B2C3", "kind": "creality", "value": "06001", "color": "FE98FE"}
    assert client.post("/api/rfid/1/written", json=b).status_code == 200
    assert row()["creality"]["color"] == "FE98FE" == row()["qidi"]["color_rgb"]
    assert client.post("/api/rfid/1/written", json={**b, "color": "pink"}).status_code == 400
    s["filament"]["multi_color_hexes"] = "000000,FFFFFF"                   # all neutral: the first
    s["extra"] = {}
    assert tag_color(s) == "000000"


def test_multicolor_fill(settings, http, world, monkeypatch):
    from fastapi.testclient import TestClient
    from app.colors import Colors
    from app.main import create_app
    init = Colors.__init__
    monkeypatch.setattr(Colors, "__init__", lambda self, *a: init(self, *a, pause=0))
    for i, name in ((1, "Dual Silk Red Blue"), (2, "Rainbow"), (3, "Gradient"), (4, "Tri Color")):
        world.spools[i]["filament"].update(id=i, name=name, extra={"spooldb_filament_id": f'"{i}"'} if i in (2, 3) else {})
    world.spools[1]["extra"]["tdfp_code"] = '"AAA"'
    world.tdfp.add("AAA", "Polymaker", "PETG", "Red Blue", "#FF0000,#0000FF", external_id="spoolman:1")
    world.tdfp.filaments = {"2": {"rgb": "#FF0000,#00FF00,#0000FF"}, "3": {"rgb": "#FF0000"}}
    settings.tdfp_api_key = world.tdfp.KEY
    with TestClient(create_app(settings, http)) as c:
        c.post("/api/sync/poll", json={})
        t = c.get("/api/colors").json()
        assert [f["id"] for f in t["fill"]] == [1] and t["to_look_up"] == 2 and [x["why"] for x in t["left"]] == ["not linked to 3DFP"]
        c.post("/api/colors/look-up")
        for _ in range(200):
            t = c.get("/api/colors").json()
            if not t["running"]:
                break
            time.sleep(0.02)
        assert {f["id"]: len(f["colors"]) for f in t["fill"]} == {1: 2, 2: 3} and {x["id"] for x in t["left"]} == {3, 4}
        assert world.spools[2]["filament"]["color_hex"] == "FFFFFF"                                    # nothing written yet
        assert c.post("/api/colors/write").json()["written"] == 2
        f = world.spools[2]["filament"]
        assert (f["color_hex"], f["multi_color_hexes"], f["multi_color_direction"]) == (None, "FF0000,00FF00,0000FF", "longitudinal")
        assert world.spools[1]["filament"]["multi_color_direction"] == "coaxial" and not c.get("/api/colors").json()["fill"]
