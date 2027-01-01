import httpx
"""Stage 2: 3DFP link wizard and sync, against the fake 3DFP API."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import Fake3DFP


@pytest.fixture
def tdfp(world):
    t = world.tdfp
    # Same spools as Spoolman #1-#5, 3DFP colors slightly off, 3DFP weights differ.
    t.add("AAA111", "Polymaker", "PETG", "Black", "#020202", 700)           # -> #1 (in Q2 1)
    t.add("BBB222", "Polymaker", "PETG", "White", "#FDFDFD", 760, location="Q2 AMS Slot 2")  # -> #2
    t.add("CCC333", "eSUN", "PLA+", "Red", "#F20A0A", 800)                  # -> #3
    t.add("DDD444", "eSun", "PLA", "Blue", "#0000F0", 790, location="SPARKX i7 -Den CFS Lite Slot 3")  # -> #4
    t.add("EEE555", "Polymaker", "ABS", "Gray", "#8A8A8A", 400)             # -> #5 (weight off: weak)
    t.add("ZZZ999", "Sunlu", "PETG", "Green", "#00AA00", 1000)              # only in 3DFP
    return t


@pytest.fixture
def client(settings, http, tdfp):
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        yield c


def link_all(client):
    cand = client.get("/api/link/candidates").json()
    pairs = [{"code": p["code"], "spool_id": p["spool_id"]} for p in cand["pairs"]]
    return cand, client.post("/api/link/apply", json={"pairs": pairs, "create": []}).json()


def code_of(world, sid):
    raw = world.spools[sid]["extra"].get("tdfp_code")
    return json.loads(raw) if raw else None


def test_wizard_matches_and_links(client, world, tdfp):
    cand, res = link_all(client)
    got = {p["code"]: p["spool_id"] for p in cand["pairs"]}
    assert got == {"AAA111": 1, "BBB222": 2, "CCC333": 3, "DDD444": 4, "EEE555": 5}
    assert [t["code"] for t in cand["tdfp_only"]] == ["ZZZ999"] and cand["spoolman_only"] == []
    assert res == {"linked": 5, "created": 0}
    assert code_of(world, 3) == "CCC333" and tdfp.spools["CCC333"]["external_id"] == "spoolman:3"
    # linking changes no weights or locations
    assert tdfp.spools["AAA111"]["remaining_grams"] == 700
    assert tdfp.spools["AAA111"]["location"] == "Shelf" and tdfp.spools["EEE555"]["location"] == "Shelf"
    assert tdfp.spools["DDD444"]["location"] == "SPARKX i7 -Den CFS Lite Slot 3"
    again = client.get("/api/link/candidates").json()
    assert again["pairs"] == [] and len(again["linked"]) == 5


def test_duplicates_told_apart_by_weight(client, world, tdfp):
    from tests.conftest import mk_spool
    world.spools[7] = mk_spool(7, "eSun", "PLA", "Blue", "0000FF", "Shelf", remaining=120)
    tdfp.add("DUP777", "eSun", "PLA", "Blue", "#0000FF", 130)
    tdfp.spools["DDD444"]["remaining_grams"] = 790
    got = {p["code"]: p["spool_id"] for p in client.get("/api/link/candidates").json()["pairs"]}
    assert got["DUP777"] == 7 and got["DDD444"] == 4


def test_new_3dfp_spool_created_in_spoolman(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    assert not any(code_of(world, i) == "ZZZ999" for i in world.spools)   # pre-existing: not auto-created
    tdfp.add("NEW123", "Sunlu", "PLA", "Matte Orange", "#FF7F3F", 1000, location="Q2 AMS Slot 3")
    client.post("/api/sync/poll")
    new = next(s for s in world.spools.values() if code_of(world, s["id"]) == "NEW123")
    assert new["location"] == "Q2 3" and new["remaining_weight"] == 1000
    assert new["filament"]["vendor"]["name"] == "Sunlu" and new["filament"]["color_hex"] == "FF7F3F"
    assert new["filament"]["density"] == 1.24
    assert tdfp.spools["NEW123"]["external_id"] == f"spoolman:{new['id']}"
    n = len(world.spools)
    client.post("/api/sync/poll")
    assert len(world.spools) == n                        # not created twice


def test_deleted_in_3dfp_archives(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.delete("EEE555")
    client.post("/api/sync/poll")
    assert world.spools[5]["archived"] is True


def test_scan_unknown_label_links_or_creates(client, world, tdfp):
    link_all(client)
    # label of a 3DFP spool that already points at Spoolman #3 by external_id, but the extra field got lost
    world.spools[3]["extra"] = {}
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/ccc333"}).json()
    assert r["kind"] == "spool" and r["spool_id"] == 3 and code_of(world, 3) == "CCC333"
    # brand-new spool added in 3DFP and scanned before the poll ran
    tdfp.add("FRESH1", "Elegoo", "PETG", "Clear", "#EEEEEE", 1000)
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/FRESH1"}).json()
    assert r["kind"] == "spool" and code_of(world, r["spool_id"]) == "FRESH1"


@pytest.mark.asyncio
def test_without_key(settings, http):
    settings.tdfp_api_key = ""
    with TestClient(create_app(settings, http)) as c:
        assert c.get("/api/sync").json()["enabled"] is False
        assert c.get("/api/link/candidates").status_code == 400
        assert c.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5}).json()["ok"]
        assert c.get("/link").status_code == 200


def test_bad_key_is_reported(settings, http, tdfp):
    settings.tdfp_api_key = "3dfp_wrong"
    with TestClient(create_app(settings, http)) as c:
        r = c.get("/api/link/candidates")
        assert r.status_code == 502 and "invalid_key" in r.json()["detail"]


def test_learns_real_3dfp_slot_names():
    """Location names exactly as the user's 3DFP reports them (2026-12-19)."""
    from app.config import Printer
    from app.slots import SlotMap
    from app.sync import LocationMap
    printers = [Printer(name="QIDI Q2", alias="Q2", host="h", type="qidi"),
                Printer(name="QIDI Plus 5", alias="Plus5", host="h", type="qidi"),
                Printer(name="SPARKX i7 Den", alias="Den", host="h", type="creality"),
                Printer(name="SPARKX i7 Office", alias="Office", host="h", type="creality")]
    lm = LocationMap(printers, SlotMap(printers), "{printer} {slot}")
    lm.learn(["Den: Shelf 1"] * 167 + ["Office"] * 2 + [
        "Printer: Plus 5 (jKw3dtp), AMS: A-2", "Printer: Plus 5 (jKw3dtp), AMS: A-4",
        "Printer: Q2 (M4nQmby), AMS: A-1", "Printer: Q2 (M4nQmby), AMS: A-2", "Printer: Q2 (M4nQmby), AMS: A-4",
        "Printer: SPARKX i7 -Den (X1banFb), AMS: A-1", "Printer: SPARKX i7 -Den (X1banFb), AMS: A-3",
        "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-1", "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-4"])
    assert len(lm.templates) == 4
    assert lm.to_tdfp("Den C") == (True, "Printer: SPARKX i7 -Den (X1banFb), AMS: A-3")
    assert lm.to_tdfp("Plus5 1") == (True, "Printer: Plus 5 (jKw3dtp), AMS: A-1")   # empty slot, still known
    assert lm.to_tdfp("Office D") == (True, "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-4")
    assert lm.from_tdfp("Printer: Q2 (M4nQmby), AMS: A-2") == "Q2 2"
    assert lm.from_tdfp("printer: q2 (m4nqmby), ams: a-2") == "Q2 2"
    assert lm.from_tdfp("Den: Shelf 1") == "Den: Shelf 1"                            # ordinary shelf untouched
    assert lm.to_tdfp("Den: Shelf 1") == (True, "Den: Shelf 1")
    assert lm.same("Office B", "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-2")
    assert lm.to_tdfp("Shelf") == (True, None)


def test_mixed_case_codes(settings, http, world, tdfp):
    """Real 3DFP codes are case-sensitive (e.g. 'IzD4tMcfU'); wrong case gives 404 not_found."""
    t = tdfp.spools.pop("CCC333"); t["short_code"] = "cCc3x3"; tdfp.spools["cCc3x3"] = t
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        cand, res = link_all(c)
        assert any(p["code"] == "cCc3x3" for p in cand["pairs"])
        assert tdfp.spools["cCc3x3"]["external_id"] == "spoolman:3"
        assert code_of(world, 3) == "cCc3x3"
        r = c.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/cCc3x3"}).json()
        assert r["spool_id"] == 3
        assert not [l for l in c.get("/api/sync").json()["log"] if "not_found" in l["msg"]]


def test_old_uppercased_link_is_repaired(client, world, tdfp):
    """Links made by the buggy version: Spoolman holds the code uppercased, 3DFP has no external_id."""
    t = tdfp.spools.pop("EEE555"); t["short_code"] = "eEe5x5"; tdfp.spools["eEe5x5"] = t
    link_all(client)
    world.spools[5]["extra"]["tdfp_code"] = json.dumps("EEE5X5")
    tdfp.spools["eEe5x5"]["external_id"] = None
    client.post("/api/sync/poll")
    assert tdfp.spools["eEe5x5"]["external_id"] == "spoolman:5"


def test_archived_in_spoolman_empties_in_3dfp(client, world, tdfp):
    link_all(client)
    world.spools[1]["archived"] = True          # used up and archived in Spoolman
    client.post("/api/sync/poll")
    assert tdfp.spools["AAA111"]["remaining_grams"] == 0
    tdfp.calls.clear()
    client.post("/api/sync/poll")               # sent once, not every sync
    assert ("PATCH", "/my/spools") not in tdfp.calls
    assert tdfp.spools["BBB222"]["remaining_grams"] == 760   # others untouched
    # an archived spool that was never linked is left alone
    world.spools[6]["archived"] = True
    client.post("/api/sync/poll")
    assert not [l for l in client.get("/api/sync").json()["log"] if "failed" in l["msg"]]


def test_filament_swatch_label(client, world, tdfp):
    link_all(client)
    tdfp.spools["CCC333"]["filament_id"] = 4521
    client.post("/api/sync/poll")
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/filaments/details/4521"}).json()
    assert r["kind"] == "spool" and r["spool_id"] == 3          # only one spool of that filament
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/filaments/details/100"}).json()
    assert r["kind"] == "choose" and len(r["spools"]) == 4     # several: user picks
    r = client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/filaments/details/9"}).json()
    assert r["kind"] == "unknown" and "swatch" in r["error"]


def test_tdfp_list_follows_pages_if_paged():
    import asyncio
    from app.tdfp import Tdfp
    seen = []

    def handler(req):
        page = int(req.url.params.get("page", "1"))
        seen.append(page)
        rows = {1: [{"short_code": "A"}, {"short_code": "B"}], 2: [{"short_code": "C"}]}[page]
        return httpx.Response(200, json={"data": rows, "total": 3, "as_of": "t1", "deleted": []})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await Tdfp(http, "3dfp_x").spools()
    res = asyncio.run(go())
    assert [r["short_code"] for r in res["data"]] == ["A", "B", "C"] and seen == [1, 2] and res["as_of"] == "t1"


def test_tdfp_list_unpaged_is_one_call():
    import asyncio
    from app.tdfp import Tdfp
    calls = []

    def handler(req):
        calls.append(str(req.url))
        return httpx.Response(200, json={"data": [{"short_code": "A"}], "deleted": ["Z"], "as_of": "t2"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await Tdfp(http, "3dfp_x").spools(updated_since="t1")
    res = asyncio.run(go())
    assert len(calls) == 1 and "updated_since=t1" in calls[0] and res["deleted"] == ["Z"]


def test_multicolor_filament_matches_and_is_reused(client, world, tdfp):
    from app.sync import match_score
    f = {"name": "Silk Red Blue", "material": "PLA", "vendor": {"name": "Sunlu"}, "multi_color_hexes": "C02020,2030C0"}
    t = {"brand": "Sunlu", "material": "PLA", "color": "Dual", "rgb": "#2030C0"}
    assert match_score(t, {"id": 1, "filament": f}, 8) > 0
    assert match_score({**t, "rgb": "#00FF00"}, {"id": 1, "filament": f}, 8) == 0
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.add("DUAL1", "Sunlu", "PLA", "Red Blue", "#C02020", 1000, mtype="Silk")
    client.post("/api/sync/poll")
    fid = next(i for i, x in world.filaments.items() if "Red Blue" in x["name"])
    world.filaments[fid].pop("color_hex")
    world.filaments[fid]["multi_color_hexes"] = "C02020,2030C0"      # given its colors by hand
    n = len(world.filaments)
    tdfp.add("DUAL2", "Sunlu", "PLA", "Red Blue", "#C02020", 1000, mtype="Silk")
    client.post("/api/sync/poll")
    assert any(code_of(world, i) == "DUAL2" for i in world.spools) and len(world.filaments) == n


def test_spools_spoolman_used_to_refuse_are_created(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.add("TWO", "Sunlu", "PLA", "Red Blue", "#C02020,#2030C0", 1000, mtype="Silk")
    tdfp.add("BOW", "Sunlu", "PLA", "Rainbow", "#FF0000,#00FF00,#0000FF", 1000, mtype="Silk")
    tdfp.add("LONG", "Sunlu", "PLA", "Very " * 20 + "Red", "#C02020", 1000)
    tdfp.add("ODD", "Sunlu", "PLA", "Clear", "transparent", 1000)
    client.post("/api/sync/poll")
    made = {code_of(world, i): s["filament"] for i, s in world.spools.items()}
    assert made["TWO"]["multi_color_hexes"] == "C02020,2030C0" and made["TWO"]["multi_color_direction"] == "coaxial"
    assert "color_hex" not in made["TWO"] and made["BOW"]["multi_color_direction"] == "longitudinal"
    assert len(made["LONG"]["name"]) <= 64 and made["LONG"]["color_hex"] == "C02020"
    assert "color_hex" not in made["ODD"] and "multi_color_hexes" not in made["ODD"]


def test_a_refusal_says_why():
    import httpx
    from app.spoolman import error_text, parse_colors
    req = httpx.Request("POST", "http://sm/api/v1/filament")
    res = httpx.Response(422, request=req, json={"detail": [{"loc": ["body", "color_hex"], "msg": "bad", "input": "A,B"}]})
    assert error_text(httpx.HTTPStatusError("x", request=req, response=res)) == \
        "HTTP 422 from /api/v1/filament: color_hex: bad (sent 'A,B')"
    assert error_text(httpx.ConnectError("no route")) == "no route"
    assert parse_colors("#f00 / 00ff00ff,,x") == ["FF0000", "00FF00"] and parse_colors(None) == []


def test_a_filament_fixed_by_hand_is_reused(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.add("NOCOL1", "Sunlu", "PETG", "Mystery", None, 1000)
    tdfp.add("CLEAR1", "Sunlu", "PETG", "Clear", "#FFFFFF", 1000)
    client.post("/api/sync/poll")
    by_name = {f["name"]: f for f in world.filaments.values()}
    next(f for n, f in by_name.items() if "Mystery" in n)["color_hex"] = "C02020"      # 3DFP has none
    next(f for n, f in by_name.items() if "Clear" in n)["color_hex"] = "FFFFFF00"      # opacity set to 0
    n = len(world.filaments)
    tdfp.add("NOCOL2", "Sunlu", "PETG", "Mystery", None, 1000)
    tdfp.add("CLEAR2", "Sunlu", "PETG", "Clear", "#FFFFFF", 1000)
    tdfp.add("OTHER", "Sunlu", "PETG", "Clear", "#00FF00", 1000)                        # another color is another filament
    client.post("/api/sync/poll")
    made = {code_of(world, i): s for i, s in world.spools.items()}
    assert {"NOCOL2", "CLEAR2", "OTHER"} <= set(made) and len(world.filaments) == n + 1
    tdfp.add("GLASS", "Sunlu", "PETG", "Glass", "#FFFFFF40", 1000)
    client.post("/api/sync/poll")
    glass = next(s for i, s in world.spools.items() if code_of(world, i) == "GLASS")
    assert glass["filament"]["color_hex"] == "FFFFFF40"


def test_quota_headers_kept(client, world, tdfp):
    inner = tdfp.handle
    def with_quota(req):
        r = inner(req)
        r.headers["X-RateLimit-Limit"] = "1000"; r.headers["X-RateLimit-Remaining"] = "824"
        return r
    tdfp.handle = with_quota
    client.post("/api/sync/poll")
    q = client.get("/api/meta").json()["tdfp"]["quota"]
    assert q["limit"] == 1000 and q["remaining"] == 824 and q["used"] == 176 and not q["reset_since"]


def test_weights_and_locations_stay_apart(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.calls.clear()
    r = client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 3}).json()
    client.post("/api/undo", json={"history_id": r["history_id"]})
    world.spools[5]["location"], world.spools[1]["remaining_weight"] = "Drawer 2", 612.4
    assert not tdfp.calls                                                   # switching asks 3DFP nothing
    tdfp.touch("CCC333", location="Drawer 2", remaining_grams=5)            # and 3DFP's own changes stay there
    client.post("/api/sync/poll")
    assert tdfp.calls == [("GET", "/my/spools")]
    assert world.spools[3]["location"] == "Shelf" and world.spools[3]["remaining_weight"] == 800
    assert tdfp.spools["AAA111"]["remaining_grams"] == 700 and tdfp.spools["EEE555"]["location"] == "Shelf"


def test_page_opens_from_the_stored_copy(client, world, tdfp):
    link_all(client)
    tdfp.calls.clear()
    client.get("/api/link/candidates"); client.get("/api/sync")
    assert not tdfp.calls
    client.post("/api/sync/poll"); client.get("/api/link/candidates")
    assert tdfp.calls == [("GET", "/my/spools")]


DETAILS = {"nominal_weight": 3000, "spool_weight": 250, "temp_min": 190, "temp_max": 230, "bed_temp_min": 55, "bed_temp_max": 65}


def made(world, code):
    return next(s for i, s in world.spools.items() if code_of(world, i) == code)


def test_import_brings_size_and_temperatures(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.filaments["100"] = DETAILS
    tdfp.add("BIG1", "Sunlu", "PLA", "Orange", "#FF7F3F", 2800, location="Q2 AMS Slot 3")
    tdfp.calls.clear()
    client.post("/api/sync/poll")
    s = made(world, "BIG1")
    assert s["location"] == "Q2 3" and s["remaining_weight"] == 2800
    f = s["filament"]
    assert (f["weight"], f["spool_weight"]) == (3000, 250)
    assert json.loads(f["extra"]["nozzle_temp"]) == [190, 230] and json.loads(f["extra"]["bed_temp"]) == [55, 65]
    assert tdfp.calls.count(("GET", "/filaments/100")) == 1
    tdfp.add("BIG2", "Sunlu", "PLA", "Orange", "#FF7F3F", 3100, location="Q2 AMS Slot 3")      # same filament, slot taken
    client.post("/api/sync/poll")
    s = made(world, "BIG2")
    assert s["location"] == "Shelf" and s["initial_weight"] == 3100 and tdfp.calls.count(("GET", "/filaments/100")) == 1


def test_import_goes_on_without_temperatures(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.add("NOT1", "Sunlu", "PLA", "Teal", "#008080", 900)               # 3DFP doesn't know its filament
    client.post("/api/sync/poll")
    assert made(world, "NOT1")["filament"]["weight"] == 1000
    tdfp.used_up = True                                                     # quota gone
    tdfp.add("NOT2", "Sunlu", "PLA", "Brown", "#553311", 900)
    client.post("/api/sync/poll")
    assert made(world, "NOT2")["remaining_weight"] == 900
    assert "not filled in" in " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])


def test_import_keeps_temperatures_already_there(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.filaments["100"] = DETAILS
    world.filament_fields.update(nozzle_temp={}, bed_temp={})
    tdfp.add("ONE1", "Sunlu", "PLA", "Teal", "#008080", 900)
    client.post("/api/sync/poll")
    f = made(world, "ONE1")["filament"]
    f["weight"], f["extra"] = 750, {"nozzle_temp": "[200, 210]"}
    world.filaments[f["id"]].update(weight=750, extra={"nozzle_temp": "[200, 210]"})
    tdfp.add("ONE2", "Sunlu", "PLA", "Teal", "#008080", 700)
    client.post("/api/sync/poll")
    f = made(world, "ONE2")["filament"]
    assert f["weight"] == 750 and f["extra"] == {"nozzle_temp": "[200, 210]", "bed_temp": "[55, 65]"}


def test_deleted_in_spoolman_is_listed_not_created(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")
    tdfp.add("GONE1", "Sunlu", "PLA", "Teal", "#008080", 900)
    client.post("/api/sync/poll")
    sid = made(world, "GONE1")["id"]
    del world.spools[sid]                                                   # deleted in Spoolman's own page
    tdfp.touch("GONE1", remaining_grams=850)
    client.post("/api/sync/poll")
    client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/GONE1"})
    assert sid not in world.spools and "GONE1" in tdfp.spools
    assert [(t["code"], t["spool_id"]) for t in client.get("/api/link/candidates").json()["gone"]] == [("GONE1", sid)]
    for code in ("AAA111", "ZZZ999", "nope"):                               # linked, never linked, unknown
        assert client.post("/api/link/delete", json={"code": code}).status_code == 409
    assert {"AAA111", "ZZZ999"} <= set(tdfp.spools)
    assert client.post("/api/link/delete", json={"code": "GONE1"}).json() == {"ok": True}
    assert "GONE1" not in tdfp.spools and client.get("/api/link/candidates").json()["gone"] == []
