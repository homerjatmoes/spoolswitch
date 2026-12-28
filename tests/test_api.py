import re


def _pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


def _mediabox(pdf: bytes):
    m = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)", pdf)
    return tuple(round(float(v) / 72 * 25.4, 1) for v in m.groups())


import pytest


def loc(world, i):
    return world.spools[i]["location"]


def test_state_and_spool_list(client):
    st = client.get("/api/state").json()
    q2 = st["printers"][0]
    assert [s["label"] for s in q2["slots"]] == ["1", "2", "3", "4"]
    assert q2["slots"][0]["spool"]["id"] == 1 and q2["slots"][2]["spool"] is None
    den = st["printers"][1]
    assert [s["label"] for s in den["slots"]] == ["A", "B", "C", "D"] and den["slots"][2]["spool"]["id"] == 4
    spools = client.get("/api/spools").json()
    assert {s["id"] for s in spools} == {1, 2, 3, 4, 5}           # archived hidden
    assert spools[0]["in_slot"] is False                           # unslotted first
    assert [s["id"] for s in client.get("/api/spools?q=red").json()] == [3]


def test_switch_displaces_and_undo(client, world):
    r = client.post("/api/switch", json={"slot": "Q2-1", "spool_id": 3}).json()
    assert r["ok"] and loc(world, 3) == "Q2 1" and loc(world, 1) == "Shelf"
    assert len(r["changes"]) == 2
    u = client.post("/api/undo", json={"history_id": r["history_id"]}).json()
    assert u["ok"] and loc(world, 3) == "Shelf" and loc(world, 1) == "Q2 1"
    assert client.post("/api/undo", json={"history_id": r["history_id"]}).status_code == 409
    hist = client.get("/api/history").json()
    assert hist[0]["undone"] is True


def test_switch_into_empty_slot_and_noop(client, world):
    r = client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5}).json()
    assert loc(world, 5) == "Q2 3" and len(r["changes"]) == 1
    again = client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5}).json()
    assert again["noop"] is True


def test_move_between_slots_frees_old_slot(client, world):
    client.post("/api/switch", json={"slot": "Den-A", "spool_id": 1})
    assert loc(world, 1) == "Den A"
    st = client.get("/api/state").json()
    assert st["printers"][0]["slots"][0]["spool"] is None


def test_undo_refuses_to_clobber_later_moves(client, world):
    r = client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5}).json()
    world.spools[5]["location"] = "Drawer 9"
    u = client.post("/api/undo", json={"history_id": r["history_id"]}).json()
    assert u["skipped"] == [5] and loc(world, 5) == "Drawer 9"


def test_unload(client, world):
    r = client.post("/api/unload", json={"slot": "Den C"}).json()
    assert loc(world, 4) == "Shelf" and r["ok"]
    assert client.post("/api/unload", json={"slot": "Den C"}).json()["noop"] is True


def test_park_previous(client, world, settings):
    settings.park_location = "previous"
    client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 5})   # 5 came from "Drawer 2"
    assert loc(world, 1) == "Drawer 2"                                   # swap places
    client.post("/api/switch", json={"slot": "Q2 2", "spool_id": 3})   # 3 came from "Shelf"
    assert loc(world, 2) == "Shelf"


def test_errors(client, world):
    assert client.post("/api/switch", json={"slot": "Nope 9", "spool_id": 1}).status_code == 404
    assert client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 999}).status_code == 404
    assert client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 6}).status_code == 404  # archived
    world.sm_down = True
    r = client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 3})
    assert r.status_code == 502 and "unreachable" in r.json()["error"]


def test_resolve_and_3dfp_linking(client, world):
    r = client.post("/api/resolve", json={"text": "web+spoolman:s-3"}).json()
    assert r["kind"] == "spool" and r["spool"]["label"].startswith("eSun")
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/ABC123"}).json()
    assert r["kind"] == "tdfp" and r["linked"] is False
    # switch with link_code stores the link, then the label resolves by itself
    client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5, "link_code": "ABC123"})
    assert world.spools[5]["extra"]["tdfp_code"] == '"ABC123"' and "tdfp_code" in world.fields
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/abc123"}).json()
    assert r["kind"] == "spool" and r["spool_id"] == 5 and r["via"] == "3dfp"
    assert client.post("/api/resolve", json={"text": "web+spoolman:s-999"}).json()["kind"] == "unknown"
    # second link on an existing field (409) must still work
    client.post("/api/switch", json={"slot": "Q2 4", "spool_id": 3, "link_code": "ZZZ999"})
    assert world.spools[3]["extra"]["tdfp_code"] == '"ZZZ999"'


def test_labels_and_pages(client):
    svg = client.get("/labels/Den-C.svg")
    assert svg.status_code == 200 and svg.text.startswith("<svg") and "Den C" in svg.text
    png = client.get("/labels/Q2-1.png")
    assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    from PIL import Image; import io, zipfile
    im = Image.open(io.BytesIO(png.content))
    assert im.size == (320, 240) and im.mode == "1" and round(im.info["dpi"][0]) == 203
    dl = client.get("/labels/Den-C.png?download=1")
    assert 'filename="SpoolSwitch-Den-C.png"' in dl.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(client.get("/labels.zip").content))
    assert len(z.namelist()) == 8 and "SpoolSwitch-Den-C.png" in z.namelist()
    assert client.get("/labels/Zed-1.png").status_code == 404
    sheet = client.get("/labels").text
    assert sheet.count('download="SpoolSwitch-') == 8 * 4 + 2 * 2 + 3 and "PUBLIC_URL is not set" not in sheet
    one = client.get("/labels/Den-C.pdf?download=1")
    assert one.content[:5] == b"%PDF-" and 'filename="SpoolSwitch-Den-C.pdf"' in one.headers["content-disposition"]
    assert _pages(one.content) == 1 and _mediabox(one.content) == (40.0, 30.0)
    allp = client.get("/labels.pdf")
    assert allp.headers["content-type"] == "application/pdf" and _pages(allp.content) == 8
    den = client.get("/labels/printer/Den.pdf")
    assert _pages(den.content) == 4 and "SpoolSwitch-Den-labels.pdf" in den.headers["content-disposition"]
    assert client.get("/labels/printer/sparkx den.pdf").status_code == 200   # full name works too
    assert client.get("/labels/printer/Nope.pdf").status_code == 404
    import xml.etree.ElementTree as ET
    aml = client.get("/labels/Den-C.aml")
    assert aml.status_code == 200 and 'filename="SpoolSwitch-Den-C.aml"' in aml.headers["content-disposition"]
    root = ET.fromstring(aml.content)
    assert root.findtext("labelWidth") == "40.000" and root.findtext("labelHeight") == "30.000"
    assert root.find(".//Image/content").text   # the label image is inside
    dz = zipfile.ZipFile(io.BytesIO(client.get("/labels/printer/Den.aml.zip").content))
    assert len(dz.namelist()) == 4 and all(n.endswith(".aml") for n in dz.namelist())
    az = zipfile.ZipFile(io.BytesIO(client.get("/labels.aml.zip").content))
    assert len(az.namelist()) == len(z.namelist())
    assert 'href="/labels/Den-C.aml"' in sheet and 'href="/labels.aml.zip"' in sheet and 'href="/labels/printer/Den.aml.zip"' in sheet
    assert 'href="/labels/printer/Den.pdf"' in sheet and 'href="/labels.pdf"' in sheet
    assert sheet.count('class="printer"') == 2 and "QIDI Q2" in sheet and 'data-tab="labels"' in sheet and "/static/nav.js?v=" in sheet and "nav.js?v=2" not in sheet
    assert client.get("/").status_code == 200 and client.get("/s/Den-C").status_code == 200
    assert client.get("/static/jsQR.js").status_code == 200
    assert client.get("/health").json() == {"ok": True}
    assert client.get("/favicon.ico").status_code == 200
    assert client.get("/static/manifest.webmanifest").json()["name"] == "SpoolSwitch"
    assert 'rel="manifest"' in client.get("/").text


def test_export_spools(client):
    r = client.get("/api/export/spools").json()
    assert r["source"] == "spoolswitch" and r["version"] == 1
    ids = [s["id"] for s in r["spools"]]
    assert ids == sorted(ids) and set(ids) == {1, 2, 3, 4, 5}       # archived left out
    s1 = r["spools"][0]
    assert set(s1) == {"id", "brand", "material", "name", "colors", "color_direction", "remaining_g", "initial_g", "location", "code"}
    assert s1["brand"] and s1["material"] and s1["colors"][0].startswith("#") and s1["location"] == "Q2 1"


def test_multicolor_spools_keep_every_color(client, world):
    f = world.spools[3]["filament"]
    f.pop("color_hex")
    f.update(multi_color_hexes="C02020,2030C0", multi_color_direction="longitudinal")
    want = ["#C02020", "#2030C0"]
    exported = {s["id"]: s for s in client.get("/api/export/spools").json()["spools"]}
    assert exported[3]["colors"] == want and exported[3]["color_direction"] == "longitudinal"
    assert exported[4]["colors"] == ["#0000FF"] and exported[4]["color_direction"] is None
    item = next(s for s in client.get("/api/spools").json() if s["id"] == 3)
    assert item["colors"] == want and item["color"] == "#C02020"


def test_see_through_colors_keep_their_opacity(client, world):
    world.spools[3]["filament"]["color_hex"] = "FFFFFF00"
    world.spools[4]["filament"]["color_hex"] = "0000FFFF"
    out = {s["id"]: s["colors"] for s in client.get("/api/export/spools").json()["spools"]}
    assert out[3] == ["#FFFFFF00"] and out[4] == ["#0000FF"]


def test_pages_are_not_kept_by_the_browser(client):
    for path in ("/", "/link", "/labels"):
        assert client.get(path).headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/api/state").headers


def test_pages_load_nav_for_this_version(client):
    from app import __version__
    for path in ["/", "/link", "/labels/spools", "/labels"]:
        r = client.get(path)
        assert r.status_code == 200 and f"/static/nav.js?v={__version__}" in r.text and "nav.js?v=2" not in r.text, path
        assert r.headers.get("cache-control") == "no-cache", path


def test_orca_slots(client):
    r = client.get("/api/orca/slots").json()
    assert r["source"] == "spoolswitch" and r["version"] == 1
    q2 = next(p for p in r["printers"] if p["alias"] == "Q2")
    assert [s["slot"] for s in q2["slots"]] == [0, 1, 2, 3]
    first = q2["slots"][0]
    assert first["spool_id"] == 1 and first["colors"][0].startswith("#") and first["material"] and first["brand"]
    assert any(s["spool_id"] is None and "colors" not in s for s in q2["slots"] + [x for p in r["printers"] for x in p["slots"]])


def test_orca_slots_material_temps(client, settings, world):
    """Spoolman's own temperature wins, then brand + material, then material; none leaves it to OrcaSlicer."""
    def slot(sid):
        printers = client.get("/api/orca/slots").json()["printers"]
        s = next(x for p in printers for x in p["slots"] if x["spool_id"] == sid)
        return s["nozzle_temp"], s["bed_temp"]
    assert slot(1) == (None, None)
    settings.material_temps = {"petg": {"nozzle": 240, "bed": 75}, "pla": {"nozzle": 215, "bed": 60},
                               "esunpla": {"nozzle": 205}}
    assert slot(1) == (240, 75)
    assert slot(4) == (205, 60)      # the brand's nozzle, the material's bed
    world.spools[1]["filament"]["settings_extruder_temp"] = 250
    assert slot(1) == (250, 75)


def test_material_temps_config(tmp_path, caplog):
    from app.config import Settings, load_material_temps
    f = tmp_path / "config.yaml"
    f.write_text("printers: []\n")
    assert load_material_temps(f) == {}
    f.write_text("material_temps:\n  PLA: {nozzle: 215, bed: 60}\n  Bambu Lab ABS: {nozzle: 270}\n"
                 "  PETG: {nozzle: hot, bed: 70}\n  TPU: 230\n")
    s = Settings(material_temps=load_material_temps(f))
    assert s.temps_for("SUNLU", "PLA+") == {"nozzle": 215, "bed": 60}
    assert s.temps_for("Bambu Lab", "ABS") == {"nozzle": 270}
    assert s.temps_for("QIDI", "ABS") == {} and s.temps_for("X", "") == {}
    assert s.temps_for("X", "PETG") == {"bed": 70}
    assert "TPU" in caplog.text and "hot" in caplog.text
