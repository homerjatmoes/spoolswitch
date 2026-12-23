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
    # weights: Spoolman is authoritative (800 g each in the fake)
    assert tdfp.spools["AAA111"]["remaining_grams"] == 800
    # linking changes no locations: a difference doesn't say which side is current
    assert tdfp.spools["AAA111"]["location"] == "Shelf" and tdfp.spools["EEE555"]["location"] == "Shelf"
    assert tdfp.spools["DDD444"]["location"] == "SPARKX i7 -Den CFS Lite Slot 3"
    # the explicit button copies printer slots from Spoolman, translated to 3DFP's slot names
    r = client.post("/api/sync/push-slots").json()
    assert r == {"moved_out": 0, "moved_in": 1, "unmapped_printers": []}
    assert tdfp.spools["AAA111"]["location"] == "Q2 AMS Slot 1"
    assert tdfp.spools["EEE555"]["location"] == "Shelf"          # shelf differences left alone
    again = client.get("/api/link/candidates").json()
    assert again["pairs"] == [] and len(again["linked"]) == 5


def test_duplicates_told_apart_by_weight(client, world, tdfp):
    from tests.conftest import mk_spool
    world.spools[7] = mk_spool(7, "eSun", "PLA", "Blue", "0000FF", "Shelf", remaining=120)
    tdfp.add("DUP777", "eSun", "PLA", "Blue", "#0000FF", 130)
    tdfp.spools["DDD444"]["remaining_grams"] = 790
    got = {p["code"]: p["spool_id"] for p in client.get("/api/link/candidates").json()["pairs"]}
    assert got["DUP777"] == 7 and got["DDD444"] == 4


def test_switch_pushes_moves_in_safe_order(client, world, tdfp):
    link_all(client)
    # spool 3 (CCC333) into Q2 1, where spool 1 (AAA111) sits in both systems
    r = client.post("/api/switch", json={"slot": "Q2 1", "spool_id": 3}).json()
    assert r["ok"]
    assert tdfp.spools["CCC333"]["location"] == "Q2 AMS Slot 1" and tdfp.spools["AAA111"]["location"] == "Shelf"
    # undo moves both back, again without tripping the occupied-slot rule
    client.post("/api/undo", json={"history_id": r["history_id"]})
    assert tdfp.spools["AAA111"]["location"] == "Q2 AMS Slot 1" and tdfp.spools["CCC333"]["location"] == "Shelf"
    st = client.get("/api/sync").json()
    assert not [l for l in st["log"] if "conflict" in l["msg"]]


def test_unknown_location_is_reported_not_fatal(client, world, tdfp):
    link_all(client)
    r = client.post("/api/switch", json={"slot": "Q2 4", "spool_id": 3})
    assert r.status_code == 200 and world.spools[3]["location"] == "Q2 4"
    assert tdfp.spools["CCC333"]["location"] == "Q2 AMS Slot 4"
    world.spools[2]["location"] = "Drawer 9"           # a shelf name 3DFP doesn't have
    client.post("/api/sync/poll")
    log = " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])
    assert "invalid_location" in log and "My Locations" in log


def test_poll_applies_3dfp_moves_but_ignores_own_echo(client, world, tdfp):
    link_all(client)
    client.post("/api/sync/poll")                      # sees our own pushes come back
    assert world.spools[1]["location"] == "Q2 1"       # unchanged by the echo
    tdfp.touch("CCC333", location="Drawer 2")          # moved with 3DFP Quick Scan
    client.post("/api/sync/poll")
    assert world.spools[3]["location"] == "Drawer 2"
    tdfp.touch("CCC333", location="SPARKX i7 -Den CFS Lite Slot 1")   # Quick Scan into a slot
    client.post("/api/sync/poll")
    assert world.spools[3]["location"] == "Den A"      # stored in SpoolSwitch's own slot text
    tdfp.touch("BBB222", remaining_grams=612)          # spool weighed, corrected in 3DFP
    client.post("/api/sync/poll")
    assert world.spools[2]["remaining_weight"] == 612
    client.post("/api/sync/weights")                   # and it isn't pushed back over
    assert tdfp.spools["BBB222"]["remaining_grams"] == 612
    world.spools[2]["remaining_weight"] = 590.2        # printer uses some: Spoolman -> 3DFP again
    client.post("/api/sync/weights")
    client.post("/api/sync/poll")                      # our own push echoing back changes nothing
    assert tdfp.spools["BBB222"]["remaining_grams"] == 590 and world.spools[2]["remaining_weight"] == 590.2


def test_spoolman_side_edit_is_pushed_on_poll(client, world, tdfp):
    link_all(client)
    world.spools[5]["location"] = "Q2 3"               # edited in Spoolman's own UI
    client.post("/api/sync/poll")
    assert tdfp.spools["EEE555"]["location"] == "Q2 AMS Slot 3"
    world.spools[5]["location"] = "Shelf"              # a bare Shelf takes it out of the slot
    client.post("/api/sync/poll")
    assert tdfp.spools["EEE555"]["location"] == "Shelf"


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


def test_weight_push_only_sends_changes(client, world, tdfp):
    link_all(client)
    tdfp.calls.clear()
    client.post("/api/sync/weights")
    assert ("PATCH", "/my/spools") not in tdfp.calls     # nothing changed
    world.spools[1]["remaining_weight"] = 612.4
    client.post("/api/sync/weights")
    assert tdfp.spools["AAA111"]["remaining_grams"] == 612
    assert tdfp.calls.count(("PATCH", "/my/spools")) == 1


@pytest.mark.asyncio
async def test_print_end_queues_weight_push(settings, http, world, tdfp):
    from app.slots import SlotMap
    from app.spoolman import Spoolman
    from app.sync import LocationMap, Sync, SyncDB
    from app.tdfp import Tdfp
    from app.watcher import Watcher
    settings.tdfp_api_key = Fake3DFP.KEY
    sync = Sync(settings, Spoolman(http, settings.spoolman_url), Tdfp(http, Fake3DFP.KEY), SyncDB(settings.data_dir / "x.db"),
                LocationMap(settings.printers, SlotMap(settings.printers), "{printer} {slot}"))
    w = Watcher(settings.printers, SlotMap(settings.printers), sync.spoolman, http)
    w.on_print_end = sync.print_finished
    w._track_print(settings.printers[0], "printing")
    assert not sync._weight_due
    w._track_print(settings.printers[0], "complete")
    assert sync._weight_due > 0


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


def test_slot_mapping_learned_and_shown(client, tdfp):
    client.get("/api/link/candidates")
    st = client.get("/api/sync").json()
    m = {x["printer"]: x for x in st["slot_mapping"]}
    assert m["QIDI Q2"]["pattern"] == "Q2 AMS Slot {n}" and m["QIDI Q2"]["source"] == "learned"
    assert m["SPARKX Den"]["slots"][2] == {"spoolswitch": "Den C", "tdfp": "SPARKX i7 -Den CFS Lite Slot 3"}
    assert ["Q2 AMS Slot 2", 1] in st["tdfp_locations"]


def test_unmapped_printer_is_never_written(settings, http, world, tdfp):
    # nothing loaded in the Den in 3DFP -> its slot names can't be learned
    tdfp.spools["DDD444"]["location"] = "Shelf"
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        link_all(c)
        assert tdfp.spools["DDD444"]["location"] == "Shelf"       # "Den C" not sent
        c.post("/api/switch", json={"slot": "Den A", "spool_id": 3})
        assert tdfp.spools["CCC333"]["location"] == "Shelf"
        log = " ".join(l["msg"] for l in c.get("/api/sync").json()["log"])
        assert "no 3DFP slot known for 'Den A'" in log
        assert not [l for l in c.get("/api/sync").json()["log"] if "invalid_location" in l["msg"]]


def test_slot_pattern_from_config(settings, http, world, tdfp):
    tdfp.spools["DDD444"]["location"] = "Shelf"
    settings.printers[1].tdfp_slot = "SPARKX i7 -Den CFS Lite Slot {n}"
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        link_all(c)
        c.post("/api/sync/push-slots")
        assert tdfp.spools["DDD444"]["location"] == "SPARKX i7 -Den CFS Lite Slot 3"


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
    assert all(x["pattern"] for x in lm.status())
    assert lm.to_tdfp("Den C") == (True, "Printer: SPARKX i7 -Den (X1banFb), AMS: A-3")
    assert lm.to_tdfp("Plus5 1") == (True, "Printer: Plus 5 (jKw3dtp), AMS: A-1")   # empty slot, still known
    assert lm.to_tdfp("Office D") == (True, "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-4")
    assert lm.from_tdfp("Printer: Q2 (M4nQmby), AMS: A-2") == "Q2 2"
    assert lm.from_tdfp("printer: q2 (m4nqmby), ams: a-2") == "Q2 2"
    assert lm.from_tdfp("Den: Shelf 1") == "Den: Shelf 1"                            # ordinary shelf untouched
    assert lm.to_tdfp("Den: Shelf 1") == (True, "Den: Shelf 1")
    assert lm.same("Office B", "Printer: SPARKX i7 -Office (gWHBPEJ), AMS: A-2")
    assert lm.to_tdfp("Shelf") == (True, None)


def test_plain_shelf_never_overwrites_specific_shelf(client, world, tdfp):
    tdfp.locations.add("den: shelf 1")
    tdfp.spools["CCC333"]["location"] = "Den: Shelf 1"    # Spoolman #3 is just "Shelf"
    link_all(client)
    client.post("/api/sync/poll")
    assert tdfp.spools["CCC333"]["location"] == "Den: Shelf 1"
    # but taking a spool out of a slot does move it out in 3DFP
    client.post("/api/unload", json={"slot": "Q2 1"})
    assert tdfp.spools["AAA111"]["location"] == "Shelf"


def test_mixed_case_codes(settings, http, world, tdfp):
    """Real 3DFP codes are case-sensitive (e.g. 'IzD4tMcfU'); wrong case gives 404 not_found."""
    t = tdfp.spools.pop("CCC333"); t["short_code"] = "cCc3x3"; tdfp.spools["cCc3x3"] = t
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        cand, res = link_all(c)
        assert any(p["code"] == "cCc3x3" for p in cand["pairs"])
        assert tdfp.spools["cCc3x3"]["external_id"] == "spoolman:3"
        assert code_of(world, 3) == "cCc3x3"
        c.post("/api/switch", json={"slot": "Q2 4", "spool_id": 3})
        assert tdfp.spools["cCc3x3"]["location"] == "Q2 AMS Slot 4"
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
    assert tdfp.spools["BBB222"]["remaining_grams"] == 800   # others untouched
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


def test_mapping_survives_empty_slots_and_restart(settings, http, world, tdfp):
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        c.get("/api/link/candidates")                 # learns from BBB222 / DDD444 in slots
    for t in tdfp.spools.values():
        t["location"] = "Shelf"                        # every slot emptied in 3DFP
        t["updated_at"] = tdfp.now()
    with TestClient(create_app(settings, http)) as c:  # restart
        link_all(c)
        st = c.get("/api/sync").json()
        assert all(m["pattern"] for m in st["slot_mapping"])
        c.post("/api/sync/push-slots")
        assert tdfp.spools["AAA111"]["location"] == "Q2 AMS Slot 1"   # put back from Spoolman
        assert any("link wizard" in l["msg"] for l in st["log"])
    with TestClient(create_app(settings, http)) as c:
        assert any("link wizard" in l["msg"] for l in c.get("/api/sync").json()["log"])  # log kept


def test_warns_when_3dfp_stores_something_else(client, world, tdfp):
    link_all(client)
    orig = tdfp._apply
    def odd(u):                                       # 3DFP files the spool somewhere else
        r = orig(u)
        if "location" in u and u["location"]:
            tdfp.spools[u["short_code"]]["location"] = "Q2 AMS"
            r["location"] = "Q2 AMS"
        return r
    tdfp._apply = odd
    client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5})
    log = " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])
    assert "3DFP stored location 'Q2 AMS'" in log and "sent 'Q2 AMS Slot 3'" in log


def test_stale_spoolman_location_never_empties_3dfp_slot(client, world, tdfp):
    """The 2026-12-19 incident: 3DFP had spools in printer slots, Spoolman had older shelf locations.
    Linking and syncing must not move them out of their 3DFP slots."""
    tdfp.locations.add("den: shelf 1")
    tdfp.spools["CCC333"]["location"] = "Q2 AMS Slot 3"     # loaded in 3DFP
    world.spools[3]["location"] = "Den: Shelf 1"           # Spoolman still says shelf
    tdfp.spools["EEE555"]["location"] = "Q2 AMS Slot 4"
    world.spools[5]["location"] = "Shelf"
    link_all(client)
    for _ in range(3):
        client.post("/api/sync/poll")
        client.post("/api/sync/weights")
    assert tdfp.spools["CCC333"]["location"] == "Q2 AMS Slot 3"
    assert tdfp.spools["EEE555"]["location"] == "Q2 AMS Slot 4"
    # a real change in Spoolman after linking is still sent
    world.spools[3]["location"] = "Den A"
    client.post("/api/sync/poll")
    assert tdfp.spools["CCC333"]["location"] == "SPARKX i7 -Den CFS Lite Slot 1"


def test_switch_on_unmapped_printer_is_sent_once_mapped(settings, http, world, tdfp):
    tdfp.spools["DDD444"]["location"] = "Shelf"            # Den not mapped yet
    settings.tdfp_api_key = Fake3DFP.KEY
    with TestClient(create_app(settings, http)) as c:
        link_all(c)
        c.post("/api/switch", json={"slot": "Den A", "spool_id": 3})
        assert tdfp.spools["CCC333"]["location"] == "Shelf"
        tdfp.touch("BBB222", location="SPARKX i7 -Den CFS Lite Slot 4")   # something loaded there in 3DFP
        c.post("/api/sync/poll")                            # learns the Den, sends the queued move
        assert tdfp.spools["CCC333"]["location"] == "SPARKX i7 -Den CFS Lite Slot 1"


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


def test_printer_renamed_in_3dfp_is_relearned(client, world, tdfp):
    link_all(client)
    # 3DFP 2.377: renaming a printer renames its AMS slots, and loaded spools follow without a new updated_at,
    # so the changes-only poll doesn't see it.
    old, new = "q2 ams slot", "QIDI Q2 Basement AMS Slot"
    tdfp.slot_locations = {l for l in tdfp.slot_locations if not l.startswith(old)} | {f"{new} {n}".lower() for n in range(1, 5)}
    tdfp.locations = tdfp.slot_locations | {"drawer 2"}
    for s in tdfp.spools.values():
        if s["location"].lower().startswith(old):
            s["location"] = new + s["location"][len(old):]
    r = client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 3}).json()
    assert r["ok"]
    assert tdfp.spools["CCC333"]["location"] == "QIDI Q2 Basement AMS Slot 3"
    log = " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])
    assert "QIDI Q2 Basement AMS Slot {n}" in log and "retry" in log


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


def test_occupied_slot_in_3dfp_is_cleared_when_spoolman_has_that_spool_elsewhere(client, world, tdfp):
    link_all(client)
    c3, c5 = code_of(world, 3), code_of(world, 5)
    assert c3 and c5
    tdfp.spools[c5]["location"] = "Q2 AMS Slot 3"          # 3DFP is behind: Spoolman has #5 in Drawer 2
    r = client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 3}).json()
    assert r["ok"]
    assert tdfp.spools[c3]["location"].lower() == "q2 ams slot 3"
    assert tdfp.spools[c5]["location"].lower() == "drawer 2"
    log = " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])
    assert f"3DFP had {c5}" in log


def test_occupied_slot_by_unlinked_spool_is_reported(client, world, tdfp):
    link_all(client)
    c3 = code_of(world, 3)
    tdfp.add("ZZZ999", "Other", "PLA", "Green", "#00FF00", location="Q2 AMS Slot 3")
    client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 3})
    assert tdfp.spools[c3]["location"].lower() != "q2 ams slot 3"
    assert tdfp.spools["ZZZ999"]["location"] == "Q2 AMS Slot 3"
    log = " ".join(l["msg"] for l in client.get("/api/sync").json()["log"])
    assert "already holds ZZZ999" in log and "isn't linked" in log


def test_conflict_occupant_shapes():
    from app.tdfp import conflict_occupant
    item = {"short_code": "AAA111", "error": {"code": "location_conflict", "message": "x", "spool": {"short_code": "bbb222"}}}
    assert conflict_occupant(item, set(), "AAA111") == "BBB222"
    item = {"short_code": "AAA111", "error": {"code": "location_conflict", "message": "Slot 3 already holds CCC333"}}
    assert conflict_occupant(item, {"CCC333", "AAA111"}, "AAA111") == "CCC333"
    assert conflict_occupant({"short_code": "A", "error": {"code": "location_conflict", "message": "full"}}, {"B"}, "A") is None
