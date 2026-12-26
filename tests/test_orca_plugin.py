import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("spoolswitch_slots", Path(__file__).parent.parent / "orcaslicer-plugins" / "spoolswitch_slots.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

PRINTERS = [
    {"name": "Qidi Q2", "alias": "Q2", "host": "192.168.2.170", "slots": [
        {"slot": 0, "label": "1", "spool_id": 7, "conflict": [], "brand": "Polymaker", "material": "PLA", "name": "Panchroma Matte Sakura",
         "colors": ["#FE98FE"], "nozzle_temp": 220, "bed_temp": 60, "density": 1.24, "diameter": 1.75},
        {"slot": 1, "label": "2", "spool_id": None, "conflict": []},
        {"slot": 2, "label": "3", "spool_id": None, "conflict": [4, 9]},
        {"slot": 3, "label": "4", "spool_id": 8, "conflict": [], "brand": "Sunlu", "material": "ABS", "name": "Black", "colors": []}]},
    {"name": "Creality SPARKX i7 - Den", "alias": "Den", "host": "192.168.2.180", "slots": []},
    {"name": "Creality SPARKX i7 - Office", "alias": "Office", "host": "192.168.2.181", "slots": []},
]
CANDS = [
    {"name": "Generic PLA @Q2", "type": "PLA", "compatible": True},
    {"name": "Generic PLA", "type": "PLA", "compatible": False},
    {"name": "Bambu PLA Basic", "type": "PLA", "compatible": True},
    {"name": "Generic ABS @Q2", "type": "ABS", "compatible": True},
]


def test_match_by_host_then_name():
    assert sp.match_printer(PRINTERS, "Anything", "http://192.168.2.180:7125")["alias"] == "Den"
    assert sp.match_printer(PRINTERS, "Qidi Q2 0.4 nozzle", "")["alias"] == "Q2"
    assert sp.match_printer(PRINTERS, "Creality SPARKX i7 0.4", "") is None          # Den and Office both fit: ambiguous
    assert sp.match_printer(PRINTERS, "Creality SPARKX i7 0.4", "", {"SPARKX": "Office"})["alias"] == "Office"


def test_preset_name_and_content():
    s = PRINTERS[0]["slots"][0]
    assert sp.preset_name(s) == "Polymaker Panchroma Matte Sakura (SS7)"
    p = sp.build_preset(s, "Generic PLA @Q2")
    assert p["inherits"] == "Generic PLA @Q2" and p["filament_colour"] == ["#FE98FE"] and p["filament_vendor"] == ["Polymaker"]
    assert p["nozzle_temperature"] == ["220"] and p["hot_plate_temp"] == ["60"] and p["filament_density"] == ["1.24"]
    assert "cool_plate_temp" not in p and "eng_plate_temp" not in p and p["textured_plate_temp"] == ["60"]
    assert p["compatible_printers"] == [] and p["compatible_printers_condition"] == ""
    no_color = sp.build_preset(PRINTERS[0]["slots"][3], "Generic ABS @Q2")
    assert no_color["filament_colour"] == ["#808080"] and "nozzle_temperature" not in no_color


def test_pick_parent_prefers_compatible_generic():
    assert sp.pick_parent("PLA", CANDS) == "Generic PLA @Q2"
    assert sp.pick_parent("abs", CANDS) == "Generic ABS @Q2"
    assert sp.pick_parent("TPU", CANDS) is None


def test_plan_slots_notes():
    plan, notes = sp.plan_slots(PRINTERS[0], 4, CANDS)
    assert [(n, s["spool_id"], parent) for n, s, parent in plan] == [(1, 7, "Generic PLA @Q2"), (4, 8, "Generic ABS @Q2")]
    assert any("several spools" in n for n in notes)
    plan, notes = sp.plan_slots(PRINTERS[0], 2, CANDS)           # the plate only has 2 slots
    assert [n for n, *_ in plan] == [1] and any("only 2" in n for n in notes)


def test_write_bundle_replaces_old_files(tmp_path):
    t = sp.write_bundle(tmp_path, "123", {"A (SS1)": {"name": "A (SS1)"}, "B (SS2)": {"name": "B (SS2)"}})
    assert (t / "bundle_metadata.json").exists() and len(list((t / "filament").glob("*.json"))) == 2
    sp.write_bundle(tmp_path, "123", {"B (SS2)": {"name": "B (SS2)", "x": 1}})
    files = list((t / "filament").glob("*.json"))
    assert [f.name for f in files] == ["B (SS2).json"] and json.loads(files[0].read_text())["x"] == 1
    assert json.loads((t / "bundle_metadata.json").read_text())["id"] == "spoolswitch_slots"


def test_should_auto():
    assert sp.should_auto("NewProject", "", "Q2", None) and sp.should_auto("ProjectOpened", "", "Q2", "Q2")
    assert sp.should_auto("PresetSelected", "printer", "Plus 5", "Q2")
    assert not sp.should_auto("PresetSelected", "printer", "Q2", "Q2")        # same printer picked again
    assert not sp.should_auto("PresetSelected", "filament", "Q2", None)       # our own slot changes
    assert not sp.should_auto("PresetSaved", "new", "Q2", None)


def test_parse_config_merges_over_defaults():
    d = sp.DEFAULT_CONFIG
    assert sp.parse_config("") == d and sp.parse_config("{}") == d and sp.parse_config("not json") == d
    c = sp.parse_config('{"spoolswitch_url": " http://192.168.2.57:8099 ", "auto_run": false, "junk": 1}')
    assert c["spoolswitch_url"] == "http://192.168.2.57:8099" and c["auto_run"] is False and "junk" not in c
    assert sp.parse_config('{"printer_map": 5}')["printer_map"] == {}


def test_fetch_slots_refuses_unset_address():
    import pytest
    with pytest.raises(RuntimeError, match="Set the SpoolSwitch address"):
        sp.fetch_slots(sp.DEFAULT_CONFIG["spoolswitch_url"])
    with pytest.raises(RuntimeError):
        sp.fetch_slots("")
