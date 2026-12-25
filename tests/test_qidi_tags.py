"""QIDI Box tags: cfg parsing, the three bytes, MIFARE Classic Tool dump."""
import json

import pytest

from app.qidi_tags import (TRAILER, Table, delta_e, mct_dump, nearest_color, parse_cfg, pick_material, pick_vendor,
                           suggest, tag_hex)
from tests.conftest import mk_spool

CFG = """[fila1]
filament = PLA Rapido
type = PLA

[fila2]
filament = PLA Matte
type = PLA

[fila4]
filament = PLA Silk

[fila7]
filament = PLA Basic

[fila9]
filament =
min_temp =

[fila39]
filament = PETG Basic

[fila41]
filament = PETG Rapido

[fila45]
filament = PETG Translucent

[fila51]
filament = ABS

[fila56]
filament = PLA+

[fila57]
filament = PLA Galaxy

[colordict]
1 = #FAFAFA
2 = #060606
7 = #FE98FE
18 = #FF362D
6 = #2850FF

[vendor_list]
0 = Generic
1 = QIDI
2 = Polymaker
3 = Overture
4 = SUNLU
5 = MarsWork
"""


@pytest.fixture
def table():
    return parse_cfg(CFG)


def test_parse_cfg(table):
    assert table.materials[2] == "PLA Matte" and 9 not in table.materials          # blank slot is not a material
    assert table.colors[7] == "FE98FE" and table.vendors[2] == "Polymaker"
    assert (len(table.materials), len(table.colors), len(table.vendors)) == (10, 5, 6)


@pytest.mark.parametrize("text", ["", "hello", "[fila1]\nfilament = PLA\n", "[colordict]\n1 = #FFFFFF\n"])
def test_parse_cfg_refuses_other_files(text):
    with pytest.raises(ValueError):
        parse_cfg(text)


def test_bytes_match_a_real_tag():
    # Block 4 and the whole dump of a tag written by the real tag app: material 2, color 7, vendor 2.
    assert tag_hex(2, 7, 2) == "02070200000000000000000000000000"
    lines = mct_dump(2, 7, 2).splitlines()
    assert len(lines) == 16 * 5 and lines[0] == "+Sector: 0"
    assert lines[5] == "+Sector: 1" and lines[6] == "02070200000000000000000000000000"
    assert lines[7] == lines[8] == "00" * 16 and lines[9] == TRAILER == "FFFFFFFFFFFFFF078069FFFFFFFFFFFF"
    assert all(len(x) == 32 for x in lines if not x.startswith("+"))
    assert lines[10] == "+Sector: 2" and lines[-1] == TRAILER


def test_bytes_must_fit():
    with pytest.raises(ValueError):
        tag_hex(256, 1, 1)
    with pytest.raises(ValueError):
        tag_hex(1, -1, 1)


def test_delta_e():
    assert delta_e("FF0000", "FF0000") == 0
    assert delta_e("000000", "FFFFFF") == pytest.approx(100, abs=0.5)
    assert delta_e("FF0000", "00FF00") == pytest.approx(delta_e("00FF00", "FF0000"))
    assert delta_e("808080", "828282") < 2 < delta_e("808080", "A0A0A0")


def test_nearest_color(table):
    assert nearest_color("FF0000", table.colors)[0] == 18             # red
    assert nearest_color("101010", table.colors)[0] == 2              # near black
    assert nearest_color("FE98FE", table.colors) == (7, 0.0)


@pytest.mark.parametrize("material,text,want", [
    ("PLA", "PLA Matte Arctic Teal", "PLA Matte"),
    ("PLA", "PLA Silk Gold", "PLA Silk"),
    ("PLA", "Galaxy Black", "PLA Galaxy"),
    ("PLA", "PLA+ High Speed Gray", "PLA Rapido"),
    ("PLA+", "Red", "PLA+"),
    ("PLA", "Red", "PLA Basic"),
    ("PETG", "PETG Translucent Red", "PETG Translucent"),
    ("PETG", "Black", "PETG Basic"),
    ("PETG", "High Speed Blue", "PETG Rapido"),
    ("ABS", "Black", "ABS"),
])
def test_pick_material(table, material, text, want):
    n, _ = pick_material(material, text, table)
    assert table.materials[n] == want


def test_pick_material_unknown(table):
    n, why = pick_material("PEEK", "Natural", table)
    assert n is None and "PEEK" in why
    assert pick_material("TPU", "Black", table)[0] is None            # list has no TPU: don't guess


@pytest.mark.parametrize("brand,want", [
    ("Polymaker", 2), ("polymaker", 2), ("Polymaker Inc.", 2), ("QIDI Tech", 1), ("Marswork", 5), ("Mars-Works", 5),
    ("Overture", 3), ("Nobody", None), ("", None),
])
def test_pick_vendor(table, brand, want):
    assert pick_vendor(brand, table) == want


def test_suggest(table):
    s = mk_spool(7, "Polymaker", "PLA", "Matte Sakura Pink", "FE98FE")
    t = suggest(s, table)
    assert (t["material"], t["color"], t["vendor"], t["hex"]) == (2, 7, 2, tag_hex(2, 7, 2)) and t["notes"] == []

    s = mk_spool(8, "Mystery Co", "ABS", "Black", "000000")
    t = suggest(s, table)
    assert t["vendor"] == 0 and any("no vendor number" in n for n in t["notes"])        # Generic, with a warning
    assert any("past QIDI's 1-50" in n for n in t["notes"])                              # ABS is slot 51

    f = mk_spool(9, "Polymaker", "PLA", "Dual", "FF0000")
    f["filament"]["multi_color_hexes"] = "FF0000,0000FF"
    assert any("several colors" in n for n in suggest(f, table)["notes"])

    nocolor = mk_spool(10, "Polymaker", "PLA", "Unknown", "")
    t = suggest(nocolor, table)
    assert t["hex"] is None and any("no color" in n for n in t["notes"])


def test_far_color_is_flagged(table):
    t = suggest(mk_spool(11, "Polymaker", "PLA", "Lime", "00FF00"), table)
    assert t["delta_e"] > 20 and any("far off" in n for n in t["notes"])


# ---- web --------------------------------------------------------------------------------
def test_tags_api(client, world):
    assert client.get("/api/tags").json() == {"cfg": None, "spools": []}              # no list uploaded yet
    assert client.post("/api/tags/cfg", content="not a list").status_code == 400
    assert client.get("/api/tags").json()["cfg"] is None                              # junk didn't replace anything

    up = client.post("/api/tags/cfg", content=CFG)
    assert up.json() == {"materials": 10, "colors": 5, "vendors": 6}
    r = client.get("/api/tags").json()
    assert r["cfg"]["vendors"]["2"] == "Polymaker" and r["cfg"]["stock_max"] == 50
    by_id = {s["id"]: s for s in r["spools"]}
    assert 6 not in by_id and [s["id"] for s in r["spools"]] == sorted(by_id, reverse=True)
    black_petg = by_id[1]["tag"]
    assert (black_petg["material"], black_petg["vendor"]) == (39, 2) and by_id[1]["written"] == ""


def test_tags_mct_download(client):
    r = client.get("/tags/spool/7.mct?m=2&c=7&v=2")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == 'attachment; filename="spool-7-020702.mct"'
    assert r.headers["content-type"] == "application/octet-stream"          # text/plain makes Chrome save it as .mct.txt
    assert r.text == mct_dump(2, 7, 2) and "02070200000000000000000000000000" in r.text
    assert client.get("/tags/spool/7.mct?m=300&c=7&v=2").status_code == 400


def test_mark_written(client, world):
    client.post("/api/tags/cfg", content=CFG)
    r = client.post("/api/tags/1/written", json={"material": 39, "color": 2, "vendor": 2})
    assert r.json() == {"written": "270202"}
    assert "qidi_tag" in world.fields and json.loads(world.spools[1]["extra"]["qidi_tag"]) == "270202"
    row = next(s for s in client.get("/api/tags").json()["spools"] if s["id"] == 1)
    assert row["written"] == "270202"
    assert client.post("/api/tags/1/written", json={"material": 1, "color": 1, "vendor": 999}).status_code == 400


def test_tags_page(client):
    html = client.get("/tags").text
    assert "MIFARE Classic Tool" in html and 'data-tab="tags"' in html
