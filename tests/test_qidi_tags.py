"""QIDI Box tags: the three bytes, MIFARE Classic Tool dump."""
import json

import pytest

from app.qidi_tags import (COLORS, MATERIALS, TRAILER, delta_e, mct_dump, nearest_color, pick_material, readable, state,
                           suggest, tag_hex)
from tests.conftest import mk_spool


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


def test_nearest_color():
    assert nearest_color("FF0000")[0] == 18             # red
    assert nearest_color("101010")[0] == 2              # near black
    assert nearest_color("FE98FE") == (7, 0.0)


@pytest.mark.parametrize("rgb,want", [
    ("66704E", 9), ("3D4429", 9), ("0B3D1E", 9), ("12332B", 9), ("0B3B40", 9),               # olive, forest, pine, teal
    ("0A1A3A", 14), ("14213D", 14), ("3B1546", 11), ("2E1A12", 21), ("3B0A12", 21),          # navy, purple, chocolate, maroon
    ("000000", 2), ("1A1A1A", 2), ("101820", 2), ("211D1B", 2), ("2B2F36", 2), ("2A3439", 2), ("3C3C3C", 2)])   # black, charcoal
def test_dark_colors_are_not_black(rgb, want):
    assert nearest_color(rgb)[0] == want


@pytest.mark.parametrize("material,text,want", [
    ("PLA", "PLA Matte Arctic Teal", "PLA Matte"), ("PLA", "PLA Silk Gold", "PLA Silk"), ("PLA", "Galaxy Black", "PLA Basic"),
    ("PLA", "Sparkle Red", "PLA Basic"), ("PLA", "PLA+ High Speed Gray", "PLA Rapido"), ("PLA+", "Red", "PLA Basic"), ("PLA", "Red", "PLA Basic"),
    ("PLA", "Carbon Black", "PLA Basic"), ("ABS", "Gunmetal Gray", "ABS Rapido"), ("PLA", "Carbon Fiber Black", "PLA-CF"),
    ("PETG", "PETG Translucent Red", "PETG Translucent"), ("PETG", "Black", "PETG Basic"), ("PETG", "High Speed Blue", "PETG Rapido"),
    ("PCTG", "Black", "PETG Basic"), ("ABS", "Black", "ABS Rapido"), ("ABS+", "Black", "ABS Rapido"), ("ASA", "Black", "ASA"),
    ("TPU", "95A Black", "TPU 95A-HF"), ("Nylon", "Easy Black", "UltraPA"), ("PA Easy", "Black", "UltraPA"), ("PA6-CF", "Black", "PA6-CF"),
    ("PC", "Clear", "PC/ABS-FR"), ("PVA", "Natural", "PLA Basic"),
])
def test_pick_material(material, text, want):
    assert MATERIALS[pick_material(material, text)[0]] == want


@pytest.mark.parametrize("material", ["PEEK", "HIPS", ""])
def test_no_tag_for_what_the_printer_lacks(material):
    n, why, _ = pick_material(material, "Natural")
    assert n is None and "set the slot on its screen" in why


def test_only_numbers_the_printer_knows():
    assert max(MATERIALS) == 50 and not {10, 23, 35, 47, 48} & set(MATERIALS) and list(COLORS) == list(range(1, 25))
    assert readable("0B1700") and readable("0B170F")
    assert not readable("331600") and not readable("0B1710")          # ABS as 51; maker 16
    assert not readable("170200") and not readable("0B0000")


def test_suggest():
    t = suggest(mk_spool(7, "Polymaker", "PLA", "Matte Sakura Pink", "FE98FE"))
    assert (t["material"], t["color"], t["vendor"], t["hex"]) == (2, 7, 0, tag_hex(2, 7, 0)) and t["notes"] == []
    assert suggest(mk_spool(8, "QIDI", "ABS", "Black", "000000"))["hex"][:6] == "0B0201"
    for material in ("PCTG", "Nylon", "PC", "PVA"):
        t = suggest(mk_spool(9, "Overture", material, "Black", "000000"))
        assert t["hex"] and len(t["notes"]) == 1

    f = mk_spool(9, "Polymaker", "PLA", "Dual", "FF0000")
    f["filament"]["multi_color_hexes"] = "FF0000,0000FF"
    assert any("several colors" in n for n in suggest(f)["notes"])

    t = suggest(mk_spool(10, "Polymaker", "PLA", "Unknown", ""))
    assert t["hex"] is None and any("no color" in n for n in t["notes"])
    assert suggest(mk_spool(11, "Polymaker", "HIPS", "Black", "000000"))["hex"] is None


def test_far_color_is_flagged():
    t = suggest(mk_spool(11, "Polymaker", "PLA", "Teal", "004040"))
    assert t["delta_e"] > 20 and any("far off" in n for n in t["notes"])


@pytest.mark.parametrize("written,want", [
    ("", ""), ("junk", ""), ("0B0200", "ok"), ("0b0202", "ok"),       # another maker below 16 makes no difference
    ("330202", "unreadable"), ("0B0211", "unreadable"), ("0E0200", "other"), ("0B0600", "other")])
def test_state_of_a_written_tag(written, want):
    assert state(written, suggest(mk_spool(5, "Polymaker", "ABS", "Black", "000000"))) == want


# ---- web --------------------------------------------------------------------------------
def test_tags_api(client, world):
    r = client.get("/api/tags").json()                                # nothing to upload first
    assert r["cfg"]["materials"]["11"] == "ABS Rapido" and r["cfg"]["vendors"] == {"0": "Generic", "1": "QIDI"}
    by_id = {s["id"]: s for s in r["spools"]}
    assert 6 not in by_id and [s["id"] for s in r["spools"]] == sorted(by_id, reverse=True)
    black_petg = by_id[1]["tag"]
    assert (black_petg["material"], black_petg["vendor"]) == (39, 0) and by_id[1]["written"] == by_id[1]["state"] == ""


def test_tags_mct_download(client):
    r = client.get("/tags/spool/7.mct?m=2&c=7&v=2")
    assert r.status_code == 200
    assert r.headers["content-disposition"] == 'attachment; filename="spool-7-020702.mct"'
    assert r.headers["content-type"] == "application/octet-stream"          # text/plain makes Chrome save it as .mct.txt
    assert r.text == mct_dump(2, 7, 2) and "02070200000000000000000000000000" in r.text
    assert client.get("/tags/spool/7.mct?m=300&c=7&v=2").status_code == 400


def test_mark_written(client, world):
    r = client.post("/api/tags/1/written", json={"material": 39, "color": 2, "vendor": 2})
    assert r.json() == {"written": "270202"}
    assert "qidi_tag" in world.fields and json.loads(world.spools[1]["extra"]["qidi_tag"]) == "270202"
    row = next(s for s in client.get("/api/tags").json()["spools"] if s["id"] == 1)
    assert row["written"] == "270202" and row["state"] == "ok"
    assert client.post("/api/tags/1/written", json={"material": 1, "color": 1, "vendor": 999}).status_code == 400
    assert client.post("/api/tags/1/written", json={"material": 51, "color": 1, "vendor": 0}).status_code == 400


def test_tags_page(client):
    html = client.get("/tags").text
    assert "MIFARE Classic Tool" in html and 'data-tab="tags"' in html
