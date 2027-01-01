"""The spool holder outside the box: a slot of its own, and when usage is counted on it."""
import pytest

from app.config import Printer
from app.slots import SlotMap
from tests.test_core import watcher  # noqa: F401

Q2, DEN = "10.0.0.1", "10.0.0.3"


def test_external_is_a_slot(client, world):
    sm = SlotMap([Printer(name="QIDI Q2", alias="Q2", host="h", type="qidi"), Printer(name="Old", host="h", type="creality", external=False)])
    assert sm.resolve("q2 external") == sm.resolve("Q2-Ext") == ("QIDI Q2", 4) and sm.resolve("Q2 4") == ("QIDI Q2", 3)
    assert sm.resolve("Q2 5") is None and sm.resolve("Old External") is None
    r = client.post("/api/switch", json={"slot": "Q2-External", "spool_id": 3}).json()
    assert world.spools[3]["location"] == "Q2 External"
    q2 = client.get("/api/state").json()["printers"][0]["slots"]
    assert [s["label"] for s in q2] == ["1", "2", "3", "4", "External"] and q2[4]["external"] and q2[4]["spool"]["id"] == 3
    assert client.get("/api/orca/slots").json()["printers"][0]["slots"][4]["spool_id"] == 3
    assert client.post("/api/resolve", json={"text": "https://spools.test/s/Q2-External"}).json()["index"] == 4
    assert client.get("/labels/Q2-External.png").status_code == 200 and "Q2 External" in client.get("/labels").text
    client.post("/api/undo", json={"history_id": r["history_id"]})
    assert world.spools[3]["location"] == "Shelf"


@pytest.mark.parametrize("host,none,box", [(Q2, "slot16", "slot0"), (DEN, "None", "C")])
async def test_usage_follows_the_external_spool(watcher, world, host, none, box):  # noqa: F811
    mr = world.mr[host]
    await watcher.tick()
    own = mr["posted"][-1]
    world.spools[3]["location"] = "Q2 External" if host == Q2 else "Den External"
    mr.update(loaded=none)
    await watcher.tick()
    assert mr["posted"][-1] == own                                   # filament at the toolhead, but nothing prints
    mr.update(state="printing", filament=False)
    await watcher.tick()
    assert mr["posted"][-1] == own                                   # nothing at the toolhead
    mr.update(filament=True)
    await watcher.tick(); await watcher.tick()
    assert mr["posted"] == [own, 3]
    mr.update(loaded=box, file="b.gcode")                            # the next print is from the box
    await watcher.tick()
    mr.update(loaded=none)                                           # the printer stops naming the slot halfway
    await watcher.tick()
    assert mr["posted"] == [own, 3, own]
    mr.update(took=1)                                                # the same file again, from the holder
    await watcher.tick()
    assert mr["posted"][-1] == 3


async def test_an_empty_holder_is_never_used(watcher, world):  # noqa: F811
    world.mr[Q2].update(loaded="slot16", state="printing")
    await watcher.tick()
    assert world.mr[Q2]["posted"] == []


async def test_the_same_slot_loaded_again_is_posted_again(watcher, world):  # noqa: F811
    await watcher.tick()
    world.mr[Q2]["loaded"] = "slot16"
    await watcher.tick()
    world.mr[Q2]["loaded"] = "slot0"
    await watcher.tick()
    assert world.mr[Q2]["posted"] == [1, 1]


def test_use_now(client, world):
    use = lambda slot: client.post("/api/external/use", json={"slot": slot})
    assert use("Q2 1").status_code == 404 and "put a spool" in use("Q2 External").json()["error"]
    client.post("/api/switch", json={"slot": "Q2 External", "spool_id": 3})
    mr = world.mr[Q2]
    assert use("Q2 External").json()["ok"] and mr["posted"][-1] == 3      # though the printer still names slot 1
    active = lambda: [s["label"] for s in client.get("/api/state").json()["printers"][0]["slots"] if s["active"]]
    poll = lambda: client.post("/api/switch", json={"slot": "Q2 3", "spool_id": 5}) and client.post("/api/unload", json={"slot": "Q2 3"})
    poll()
    assert active() == ["External"] and mr["posted"][-1] == 3
    mr["loaded"] = "slot16"; poll()
    assert active() == ["External"]
    mr["loaded"] = "slot0"; poll()                                        # slot 1 is loaded again: back to the box
    assert active() == ["1"] and mr["posted"][-1] == 1
    mr["connected"] = False
    assert use("Q2 External").status_code == 502
