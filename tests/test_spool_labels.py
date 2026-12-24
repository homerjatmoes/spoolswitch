"""Spool labels and the temperature lookup."""
import base64
import io
import json
import time
import xml.etree.ElementTree as ET
import zipfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app.main import create_app
from app.slots import _SPOOLMAN_QR
from app.spool_labels import file_name, from_spool, logo_slug, render, split_name
from tests.conftest import mk_spool
from tests.test_api import _mediabox, _pages


@pytest.mark.parametrize("material,name,own,color,want", [
    ("PLA+", "High Speed Gray Blue", "", "", ("PLA+ High Speed", "Gray Blue")),
    ("PLA", "Panchroma Matte Arctic Teal", "", "", ("PLA Panchroma Matte", "Arctic Teal")),
    ("PETG", "PETG Matte Army Blue", "", "", ("PETG Matte", "Army Blue")),
    ("PLA", "PLA+ Red", "", "", ("PLA+", "Red")),
    ("PLA", "Silk", "", "", ("PLA", "Silk")),                       # always leaves a color name
    ("PLA", "Black", "", "", ("PLA", "Black")),
    ("PLA", "Twinkling Gold", "Twinkling", "", ("PLA Twinkling", "Gold")),
    ("PLA", "Matte Galaxy Black", "", "Galaxy Black", ("PLA Matte", "Galaxy Black")),     # 3DFP knows better
    ("PLA", "Galaxy Black", "", "galaxy black", ("PLA", "Galaxy Black")),
    ("PLA", "Matte Coal", "", "Galaxy Black", ("PLA Matte", "Coal")),                     # renamed in Spoolman
    ("PLA", "-- Other -- Red", "", "Red", ("PLA", "Red")),
    ("", "", "", "", ("", "")),
])
def test_type_and_color_are_split(material, name, own, color, want):
    assert split_name(name, material, own, color) == want


def test_label_details():
    s = mk_spool(7, "QIDI", "PETG", "Rapido Blue", "1122337F")
    s["filament"].update(id=3, weight=1000, settings_bed_temp=70, extra={"nozzle_temp": "[230, 250]"})
    lb = from_spool(s)
    assert (lb["material"], lb["name"], lb["colors"], lb["qr"]) == ("PETG Rapido", "Blue", ["112233"], "WEB+SPOOLMAN:S-7")
    assert dict(lb["rows"]) == {"Nozzle": "230-250°C", "Bed": "70°C", "Weight": "1000 g", "Filament ID": "3", "Spool ID": "7"}
    assert _SPOOLMAN_QR.search(lb["qr"]).group(1) == "7" and logo_slug("QIDI") == "qidi-tech"
    assert file_name(7, lb, "50x30") == "spool-7-QIDI-PETG-Rapido-Blue-50x30"
    assert render(lb, "40x30").size == (800, 600) and render(lb, "50x30").size == (1000, 600)
    assert logo_slug("../../etc/passwd") == "etcpasswd"


def test_label_files(client, world):
    png = client.get("/labels/spool/1.png?size=50x30")
    assert png.headers["content-type"] == "image/png" and Image.open(io.BytesIO(png.content)).size == (1000, 600)
    aml = client.get("/labels/spool/1.aml")
    assert 'attachment; filename="spool-1-Polymaker-PETG-Black-40x30.aml"' == aml.headers["content-disposition"]
    root = ET.fromstring(aml.content)
    assert (root.tag, root.findtext("labelWidth"), root.findtext("labelHeight")) == ("LPAPI", "40.000", "30.000")
    inside = base64.b64decode(root.findtext("contents/WdPage/contents/Image/content"))
    assert Image.open(io.BytesIO(inside)).size == (800, 600)
    wide = ET.fromstring(client.get("/labels/spool/1.aml?size=50x30").content)
    assert wide.findtext("labelWidth") == "50.000" and wide.findtext("contents/WdPage/contents/Image/width") == "50.000"
    pdf = client.get("/labels/spool/1.pdf?size=50x30")
    assert _pages(pdf.content) == 1 and _mediabox(pdf.content) == (50.0, 30.0)
    assert client.get("/labels/spool/6.png").status_code == 404        # archived
    assert client.get("/labels/spool/1.exe").status_code == 404
    assert client.get("/labels/spool/1.png?size=9x9").status_code == 400


def test_bulk_files(client):
    z = zipfile.ZipFile(io.BytesIO(client.get("/labels/spools.zip?ids=3,1,3&size=50x30").content))
    assert z.namelist() == ["spool-3-eSun-PLA-Red-50x30.aml", "spool-1-Polymaker-PETG-Black-50x30.aml"]
    pdf = client.get("/labels/spools.pdf?ids=1,2,3")
    assert _pages(pdf.content) == 3 and _mediabox(pdf.content) == (40.0, 30.0)
    for bad in ("ids=", "ids=x", "ids=" + ",".join(map(str, range(1, 400)))):
        assert client.get("/labels/spools.pdf?" + bad).status_code == 400
    assert client.get("/labels/spools.exe?ids=1").status_code == 404
    assert client.get("/labels/Q2-1.png").status_code == 200            # slot labels still answer


def test_page_and_list(client, world):
    assert 'data-tab="spool-labels"' in client.get("/labels/spools").text
    assert "/labels/spools" in client.get("/static/nav.js").text
    r = client.get("/api/labels/spools").json()
    assert [s["id"] for s in r["spools"]] == [5, 4, 3, 2, 1] and r["sizes"] == ["40x30", "50x30"]
    assert r["spools"][0]["notes"] == ["no logo", "no nozzle or bed temperature"]


def test_logos_are_kept_and_can_be_replaced(client, world, settings):
    buf = io.BytesIO()
    Image.new("RGBA", (400, 60), "black").save(buf, "PNG")
    world.logos["polymaker"] = buf.getvalue()
    notes = {s["id"]: s["notes"] for s in client.get("/api/labels/spools").json()["spools"]}
    assert "no logo" not in notes[1] and "no logo" in notes[3]
    assert (settings.data_dir / "logos" / "polymaker.png").exists()
    client.get("/api/labels/spools")
    assert sorted(world.logo_asks) == ["esun", "polymaker"]              # neither is asked for twice
    (settings.data_dir / "logos" / "esun.png").write_bytes(buf.getvalue())
    assert "no logo" not in client.get("/api/labels/spools").json()["spools"][1]["notes"]
    (settings.data_dir / "logos" / "esun.png").write_bytes(b"not a picture")
    assert client.get("/labels/spool/3.png").status_code == 200          # brand printed as text


# ---- temperatures -----------------------------------------------------------------------
@pytest.fixture
def linked(settings, http, world):
    settings.tdfp_api_key = world.tdfp.KEY
    for i, s in world.spools.items():
        s["filament"].update(id=i * 10, extra={})
    world.spools[1]["filament"]["extra"] = {"spooldb_filament_id": '"111"', "td": '"3.1"'}      # from the CSV import
    world.tdfp.add("CODE2", "Polymaker", "PETG", "White", "FFFFFF", external_id="spoolman:2")
    world.tdfp.spools["CODE2"]["filament_id"] = 222                                              # through its spool
    world.spools[3]["filament"]["extra"] = {"spooldb_filament_id": '"999"'}                      # gone from 3DFP
    world.spools[4]["filament"].update(settings_extruder_temp=215, extra={"spooldb_filament_id": '"444"'})
    world.tdfp.filaments = {"111": {"temp_min": 230, "temp_max": 250, "bed_temp_min": 70, "bed_temp_max": 80},
                            "222": {"temp_min": 240, "temp_max": None, "bed_temp_min": 0, "bed_temp_max": 0},
                            "444": {"temp_min": 190, "temp_max": 230, "bed_temp_min": 50, "bed_temp_max": 60}}
    with TestClient(create_app(settings, http)) as c:
        c.post("/api/sync/poll", json={})
        yield c


def finish(c):
    for _ in range(200):
        t = c.get("/api/temps").json()
        if not t["running"]:
            return t
        time.sleep(0.02)
    raise AssertionError("still running")


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    from app.temps import Temps
    init = Temps.__init__
    monkeypatch.setattr(Temps, "__init__", lambda self, *a: init(self, *a, pause=0))


def test_temperatures_are_looked_up_then_written(linked, world, settings):
    asked = lambda: [p for _, p in world.tdfp.calls if p.startswith("/filaments/")]
    t = linked.get("/api/temps").json()
    assert t["to_look_up"] == 4 and not t["fill"] and not asked()
    assert [x["why"] for x in t["left"]] == ["not linked to 3DFP"]                                # spool 5
    before = json.dumps(world.spools)
    linked.post("/api/temps/look-up")
    t = finish(linked)
    assert {f["id"]: f["new"] for f in t["fill"]} == {
        10: {"nozzle_temp": [230, 250], "bed_temp": [70, 80]}, 20: {"nozzle_temp": [240, 240]}, 40: {"bed_temp": [50, 60]}}
    assert {x["id"]: x["why"] for x in t["left"]} == {
        20: "3DFP has no bed temp", 30: "not found on 3DFP", 50: "not linked to 3DFP"}
    assert json.dumps(world.spools) == before and not world.filament_fields                       # looking writes nothing

    r = linked.post("/api/temps/write").json()
    assert r["written"] == 3 and not r["errors"]
    assert world.spools[1]["filament"]["extra"] == {"spooldb_filament_id": '"111"', "td": '"3.1"',
                                                    "nozzle_temp": "[230, 250]", "bed_temp": "[70, 80]"}
    assert "nozzle_temp" not in world.spools[4]["filament"]["extra"]                              # had one already
    assert world.filament_fields["nozzle_temp"]["field_type"] == "integer_range"
    saved = json.loads((settings.data_dir / "backups" / r["backup"]).read_text())
    assert {f["id"] for f in saved} == {10, 20, 40} and "nozzle_temp" not in str(saved)

    n = len(asked())
    linked.post("/api/temps/look-up")
    assert not finish(linked)["fill"] and len(asked()) == n                                       # answers are kept
    assert linked.post("/api/temps/write").json()["written"] == 0


def test_lookup_stops_when_the_quota_is_used_up(linked, world):
    world.tdfp.used_up = True
    linked.post("/api/temps/look-up")
    t = finish(linked)
    assert t["error"].startswith("stopped after 0 of 4") and t["to_look_up"] == 4
    world.tdfp.used_up = False
    linked.post("/api/temps/look-up")
    assert finish(linked)["to_look_up"] == 0


def test_temperatures_need_the_key(client):
    assert client.get("/api/temps").json()["enabled"] is False
    assert client.post("/api/temps/look-up").status_code == 400


# ---- prices -----------------------------------------------------------------------------
def test_missing_prices_get_the_default(client, world):
    world.spools[1]["price"] = 34.5
    world.spools[2]["price"] = 0
    world.spools[3]["filament"]["price"] = 18
    assert [m["id"] for m in client.get("/api/prices").json()["missing"]] == [4, 5]
    assert client.post("/api/prices/fill").json() == {"written": 2, "errors": []}
    assert [world.spools[i].get("price") for i in range(1, 7)] == [34.5, 0, None, 20.0, 20.0, None]      # 6 is archived
    assert client.get("/api/prices").json()["missing"] == []


def test_default_price_setting():
    from app.config import load_settings
    env = {"SPOOLMAN_URL": "http://x"}
    get = lambda **kw: load_settings({**env, **kw}, load_config=False).default_spool_price
    assert (get(), get(DEFAULT_SPOOL_PRICE="$24.99"), get(DEFAULT_SPOOL_PRICE="")) == (20.0, 24.99, None)


def test_new_spools_from_3dfp_get_the_default(linked, world):
    linked.post("/api/link/apply", json={"pairs": [], "create": []})
    world.tdfp.add("NEWONE", "eSun", "PLA", "Pink", "FF00AA")
    linked.post("/api/sync/poll", json={})
    new = [s for s in world.spools.values() if "NEWONE" in str(s["extra"])]
    assert len(new) == 1 and new[0]["price"] == 20.0


def test_clean_logo_makes_black_on_transparent_400_wide():
    from app.spool_labels import clean_logo
    src = Image.new("RGB", (300, 120), "white")
    ImageDraw.Draw(src).rectangle((50, 30, 250, 90), fill=(20, 20, 20))
    buf = io.BytesIO(); src.save(buf, "JPEG")
    out = clean_logo(buf.getvalue())
    assert out.mode == "RGBA" and out.width == 400 and abs(out.height - 400 * 61 / 201) < 3   # trimmed to the dark part
    assert out.getpixel((200, out.height // 2)) == (0, 0, 0, 255)
    with pytest.raises(ValueError):
        clean_logo(b"not a picture")
    blank = io.BytesIO(); Image.new("RGB", (50, 50), "white").save(blank, "PNG")
    with pytest.raises(ValueError):
        clean_logo(blank.getvalue())


def test_logo_section_upload_replace_remove(client, world, settings):
    brands = client.get("/api/logos").json()["brands"]
    assert brands and brands == sorted(brands, key=lambda b: (b["has"], b["brand"].lower()))
    brand = next(b for b in brands if not b["has"])["brand"]
    pic = io.BytesIO(); im = Image.new("RGB", (200, 80), "white"); ImageDraw.Draw(im).ellipse((20, 10, 180, 70), fill="black"); im.save(pic, "PNG")
    r = client.post(f"/api/logos?brand={brand}", content=pic.getvalue(), headers={"Content-Type": "image/png"})
    assert r.status_code == 200
    slug = r.json()["slug"]
    assert (settings.data_dir / "logos" / f"{slug}.png").exists()
    row = next(b for b in client.get("/api/logos").json()["brands"] if b["brand"] == brand)
    assert row["has"] and client.get(f"/api/logos/{slug}.png").status_code == 200
    assert client.post(f"/api/logos?brand={brand}", content=b"junk").status_code == 400
    assert client.delete(f"/api/logos?brand={brand}").json()["ok"]
    assert not (settings.data_dir / "logos" / f"{slug}.png").exists()


def test_bundled_logos_are_used_and_an_upload_wins(client, world, settings):
    from app.spool_labels import BUNDLED_LOGOS
    assert {p.stem for p in BUNDLED_LOGOS.glob("*.png")} >= {"make-market", "hobby-lobby", "insignia", "3d-solutech", "smartbuy"}
    world.spools[40] = mk_spool(40, "Make Market", "PLA", "Matte Red", "FF0033", "Shelf")
    row = next(b for b in client.get("/api/logos").json()["brands"] if b["brand"] == "Make Market")
    assert row["has"] and not row["own"] and "make-market" not in world.logo_asks     # bundled: nothing downloaded
    assert client.get("/api/logos/make-market.png").status_code == 200
    pic = io.BytesIO(); Image.new("RGB", (100, 40), "black").save(pic, "PNG")
    client.post("/api/logos?brand=Make Market", content=pic.getvalue())
    row = next(b for b in client.get("/api/logos").json()["brands"] if b["brand"] == "Make Market")
    assert row["own"] and (settings.data_dir / "logos" / "make-market.png").exists()
    client.delete("/api/logos?brand=Make Market")
    row = next(b for b in client.get("/api/logos").json()["brands"] if b["brand"] == "Make Market")
    assert row["has"] and not row["own"]                                              # back to the bundled one
