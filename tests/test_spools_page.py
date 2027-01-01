"""The Spools page: location changes, archive, restore and delete, in Spoolman and 3DFP; and archived spools in the sync."""
import json

from tests.test_sync import client, code_of, link_all, tdfp  # noqa: F401


def post(client, path, body=None):
    return client.post(path, json=body if body is not None else {})


def test_page_and_archived_list(client, world):
    page = client.get("/spools").text
    assert 'data-tab="spools"' in page and "SpoolSwitch · Spools" in page and "spools.js" in page
    assert 'data-tab="rfid"' in client.get("/rfid").text
    assert {s["id"] for s in client.get("/api/rfid").json()["spools"]} == {1, 2, 3, 4, 5}
    [old] = client.get("/api/rfid?archived=true").json()["spools"]
    assert old["id"] == 6 and old["archived"] is True


def test_move_to_a_shelf(client, world, tdfp):
    link_all(client)
    places = client.get("/api/locations").json()["locations"]
    assert "Drawer 2" in places and "Shelf" in places and not [p for p in places if "slot" in p.lower() or p == "Q2 1"]
    r = post(client, "/api/spools/1/location", {"location": "Drawer 2"}).json()       # out of Q2 1
    assert world.spools[1]["location"] == "Drawer 2" == tdfp.spools["AAA111"]["location"]
    assert post(client, "/api/undo", {"history_id": r["history_id"]}).status_code == 200
    assert world.spools[1]["location"] == "Q2 1"
    for bad in ("Q2 3", "Q2 AMS Slot 3", "Empty", " "):
        assert post(client, "/api/spools/1/location", {"location": bad}).status_code == 400
    assert post(client, "/api/spools/6/location", {"location": "Shelf"}).status_code == 404
    assert client.post("/api/spools/1/archive").status_code == 415                    # not from another website


def test_archive_and_restore(client, world, tdfp):
    link_all(client)
    assert post(client, "/api/spools/1/archive").json() == {"ok": True, "tdfp": "0 g in 3DFP"}
    assert world.spools[1]["archived"] and world.spools[1]["location"] == "Shelf"      # out of its slot
    assert tdfp.spools["AAA111"]["remaining_grams"] == 0 and world.spools[1]["remaining_weight"] == 800
    client.post("/api/sync/poll")
    assert len(world.spools) == 6
    r = post(client, "/api/spools/1/restore").json()
    assert r["tdfp"] == "restored in 3DFP" and not world.spools[1]["archived"]
    assert tdfp.spools["AAA111"]["remaining_grams"] == 800
    client.post("/api/sync/poll")
    assert world.spools[1]["remaining_weight"] == 800 and world.spools[1]["location"] == "Shelf"
    assert post(client, "/api/spools/1/restore").status_code == 404                    # not archived anymore


def test_delete_in_both(client, world, tdfp):
    link_all(client)
    assert post(client, "/api/spools/5/delete").json()["tdfp"] == "deleted in 3DFP"
    assert 5 not in world.spools and "EEE555" not in tdfp.spools
    client.post("/api/sync/poll"); client.post("/api/sync/poll")
    assert 5 not in world.spools and "EEE555" not in tdfp.spools
    assert post(client, "/api/spools/5/delete").status_code == 404
    assert post(client, "/api/spools/6/delete").json()["tdfp"] == ""                    # archived, never linked
    assert 6 not in world.spools


def test_delete_refused_by_3dfp_changes_nothing(client, world, tdfp):
    link_all(client)
    tdfp.refuse_delete = True
    r = post(client, "/api/spools/5/delete")
    assert r.status_code == 502 and "nothing was changed" in r.json()["detail"]
    assert 5 in world.spools and "EEE555" in tdfp.spools


def test_duplicate_leaves_3dfp_to_the_other(client, world, tdfp):
    from tests.conftest import mk_spool
    link_all(client)
    for i in (7, 8):
        world.spools[i] = mk_spool(i, "Polymaker", "ABS", "Gray", "888888", "Shelf", extra={"tdfp_code": json.dumps("EEE555")})
    assert "another spool" in post(client, "/api/spools/7/delete").json()["tdfp"]
    assert "another spool" in post(client, "/api/spools/8/archive").json()["tdfp"]
    client.post("/api/sync/poll")
    assert tdfp.spools["EEE555"]["remaining_grams"] == 800 and 7 not in world.spools


def test_archived_spool_is_not_created_again(client, world, tdfp):
    link_all(client)
    tdfp.add("NEW123", "Sunlu", "PLA", "Matte Orange", "#FF7F3F", 1000)                # added after the wizard ran
    client.post("/api/sync/poll")
    new = next(s for s in world.spools.values() if code_of(world, s["id"]) == "NEW123")
    new["archived"], n = True, len(world.spools)
    for _ in range(3):
        client.post("/api/sync/poll")
    client.post("/api/resolve", json={"text": "https://3dfilamentprofiles.com/my/spool/NEW123"})
    assert len(world.spools) == n and tdfp.spools["NEW123"]["remaining_grams"] == 0
    cand = client.get("/api/link/candidates").json()
    assert [(t["code"], t["spool_id"]) for t in cand["used_up"]] == [("NEW123", new["id"])]
    assert [t["code"] for t in cand["tdfp_only"]] == ["ZZZ999"]
    r = post(client, "/api/link/apply", {"pairs": [], "create": ["NEW123"]}).json()
    assert r["created"] == 0 and len(world.spools) == n


def test_empty_in_3dfp_without_a_spool_is_used_up(client, world, tdfp):
    link_all(client)
    tdfp.touch("ZZZ999", remaining_grams=0)
    world.spools[9] = {**world.spools[3], "id": 9, "extra": {"tdfp_code": json.dumps("CCC333")}}
    cand = client.get("/api/link/candidates").json()
    assert cand["tdfp_only"] == [] and [(t["code"], t["spool_id"]) for t in cand["used_up"]] == [("ZZZ999", None)]
    [dup] = cand["spoolman_only"]
    assert {dup["id"], dup["same_as"]} == {3, 9}


def test_scanning_an_archived_spool_says_so(client, world, tdfp):
    link_all(client)
    world.spools[1]["archived"] = True
    for text in ("web+spoolman:s-1", "https://3dfilamentprofiles.com/my/spool/AAA111"):
        r = client.post("/api/resolve", json={"text": text}).json()
        assert r["kind"] == "unknown" and r["archived_id"] == 1 and "archived" in r["error"]
    assert "isn't in Spoolman" in client.post("/api/resolve", json={"text": "web+spoolman:s-99"}).json()["error"]
