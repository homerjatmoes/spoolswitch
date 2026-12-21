import json

import pytest

from app.slots import SlotMap, build_assignments, parse_scan
from app.spoolman import Spoolman, extra_value
from app.watcher import Watcher, parse_creality_slot, parse_qidi_slot
from tests.conftest import SM


def test_slot_resolution(printers):
    sm = SlotMap(printers)
    assert sm.resolve("Q2 1") == ("QIDI Q2", 0)
    assert sm.resolve("q2-4") == ("QIDI Q2", 3)
    assert sm.resolve("QIDI Q2 slot".replace(" slot", " 2")) == ("QIDI Q2", 1)
    assert sm.resolve("Den C") == ("SPARKX Den", 2)
    assert sm.resolve("den 3") == ("SPARKX Den", 2)  # numeric also accepted for creality
    assert sm.resolve("Shelf") is None
    assert sm.resolve("Q2 5") is None


def test_assignments_conflict_and_fallback(printers):
    from tests.conftest import mk_spool
    printers[0].fallback = {"3": 9, "4": 10}
    spools = [mk_spool(1, "a", "PLA", "x", "000000", "Q2 1"),
              mk_spool(2, "a", "PLA", "y", "000000", "q2-1"),     # conflicts with 1
              mk_spool(3, "a", "PLA", "z", "000000", "Den A"),
              mk_spool(9, "a", "PLA", "f", "000000", "Shelf")]
    a = build_assignments(spools, SlotMap(printers))
    assert ("QIDI Q2", 0) in a.conflicts and ("QIDI Q2", 0) not in a.mapping
    assert a.mapping[("SPARKX Den", 0)] == 3
    assert a.mapping[("QIDI Q2", 2)] == 9 and a.source[("QIDI Q2", 2)] == "config"
    assert ("QIDI Q2", 3) not in a.mapping  # fallback id 10 doesn't exist


def test_parse_scan(printers):
    sm = SlotMap(printers)
    assert parse_scan("web+spoolman:s-42", sm) == {"kind": "spool", "spool_id": 42}
    assert parse_scan("https://x.example/s/Den-C", sm)["kind"] == "slot"
    assert parse_scan("https://x.example/s/Nope-9", sm)["error"]
    assert parse_scan("https://3dfilamentprofiles.com/my/spool/AB12cd", sm) == {"kind": "tdfp", "code": "AB12cd"}
    assert parse_scan("https://3dfilamentprofiles.com/my/spools/AB12cd/edit", sm)["code"] == "AB12cd"
    assert parse_scan("Q2 3", sm)["kind"] == "slot"
    assert parse_scan("181", sm) == {"kind": "spool", "spool_id": 181}
    assert parse_scan("0850000000000", sm)["kind"] == "unknown"  # EAN, not a spool id
    # 3DFP links are recognized before slot links, in several shapes
    assert parse_scan("https://3dfilamentprofiles.com/s/IzD4tMcfU", sm) == {"kind": "tdfp", "code": "IzD4tMcfU"}
    assert parse_scan("3dfilamentprofiles.com/my/spools/IzD4tMcfU/edit", sm)["code"] == "IzD4tMcfU"
    assert parse_scan("https://www.3dfilamentprofiles.com/filaments/details/4521", sm) == \
        {"kind": "tdfp_filament", "filament_id": 4521}
    assert parse_scan("https://3dfilamentprofiles.com/my/spool/AB12cd?ref=label", sm)["code"] == "AB12cd"
    assert parse_scan("IZD4TMCFU", sm) == {"kind": "tdfp", "code": "IZD4TMCFU"}
    # the real label format (user's 3DFP spool label, 2026-12-19)
    assert parse_scan("https://spooldb.com/se/4t0zc9Blh", sm) == {"kind": "tdfp", "code": "4t0zc9Blh"}
    assert parse_scan("spooldb.com/s/4t0zc9Blh", sm)["code"] == "4t0zc9Blh"
    assert parse_scan("https://spooldb.com/f/4521", sm) == {"kind": "tdfp_filament", "filament_id": 4521}
    assert parse_scan("https://3dfilamentprofiles.com/", sm)["kind"] == "unknown"


def test_parsers():
    assert parse_qidi_slot("slot2", 4) == 2 and parse_qidi_slot(0, 4) == 0
    assert parse_qidi_slot("", 4) is None and parse_qidi_slot(None, 4) is None
    assert parse_qidi_slot("slot7", 4) is None
    assert parse_creality_slot({"T1": {"filament": "B"}}, 4) == 1
    assert parse_creality_slot({"T1": {"filament": "None"}}, 4) is None
    assert parse_creality_slot({"state": "x"}, 4) is None


def test_extra_value():
    assert extra_value({"extra": {"tdfp_code": '"AB1"'}}, "tdfp_code") == "AB1"
    assert extra_value({"extra": {}}, "tdfp_code") is None
    assert extra_value({"extra": {"tdfp_code": '""'}}, "tdfp_code") is None


@pytest.fixture
def watcher(printers, http):
    return Watcher(printers, SlotMap(printers), Spoolman(http, SM), http)


@pytest.mark.asyncio
async def test_watcher_posts_once_and_follows_swap(watcher, world):
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == [1]       # Q2 slot0 -> spool 1
    assert world.mr["10.0.0.3"]["posted"] == [4]       # Den C -> spool 4
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == [1]       # not re-posted while unchanged
    world.spools[3]["location"] = "Q2 1"; world.spools[1]["location"] = "Shelf"
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == [1, 3]    # mapping changed while slot stayed active
    world.mr["10.0.0.1"]["loaded"] = "slot1"
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == [1, 3, 2]


@pytest.mark.asyncio
async def test_watcher_edge_cases(watcher, world):
    world.mr["10.0.0.1"]["connected"] = False
    world.mr["10.0.0.3"]["loaded"] = "None"
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == [] and world.mr["10.0.0.3"]["posted"] == []
    assert "not connected" in watcher.status["QIDI Q2"].note
    # unmapped slot leaves previous spool alone, printer offline is silent
    world.mr["10.0.0.1"]["connected"] = True; world.mr["10.0.0.1"]["loaded"] = "slot3"
    world.mr["10.0.0.3"]["up"] = False
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == []
    assert watcher.status["SPARKX Den"].reachable is False
    # conflict: two spools claim the active slot -> neither used
    world.mr["10.0.0.1"]["loaded"] = "slot0"; world.spools[3]["location"] = "Q2 1"
    await watcher.tick()
    assert world.mr["10.0.0.1"]["posted"] == []
    # Spoolman down: no crash
    world.sm_down = True
    await watcher.tick()


def test_missing_config_writes_starter(tmp_path):
    from app.config import load_printers
    p = tmp_path / "sub" / "config.yaml"
    printers = load_printers(p)
    assert p.exists() and [x.alias for x in printers] == ["Q2", "Plus5", "Den", "Office"]
    assert [x.label for x in printers] == ["Q2", "Plus5", "i7 Den", "i7 Office"]
    assert printers[2].name == "Creality SPARKX i7 - Den" and printers[2].location(2, "{printer} {slot}") == "Den C"


def test_spoolman_url_required():
    import pytest
    from app.config import load_settings
    with pytest.raises(ValueError, match="SPOOLMAN_URL is not set"):
        load_settings({}, load_config=False)
    assert load_settings({"SPOOLMAN_URL": "http://sm:7912/"}, load_config=False).spoolman_url == "http://sm:7912"
