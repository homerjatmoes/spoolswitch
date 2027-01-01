import importlib.util
import json
from pathlib import Path

[FILE] = (Path(__file__).parent.parent / "orcaslicer-plugins").glob("spoolswitch_slots_*_any.py")      # one version at a time
spec = importlib.util.spec_from_file_location("spoolswitch_slots", FILE)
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


STOCK = [{"name": n, "type": t, "compatible": c, "visible": v} for n, t, c, v in (
    ("PolyLite ABS @System", "ABS", False, True), ("PolyLite ABS @Qidi Q2 0.4 nozzle", "ABS", True, False),
    ("PolyLite ABS @Qidi X-Plus 5 0.4 nozzle", "ABS", False, False), ("Generic ABS @Qidi Q2 0.4 nozzle", "ABS", True, True),
    ("Bambu ABS @Qidi Q2 0.4 nozzle", "ABS", True, False), ("CR-PLA @SPARKX i7-all", "PLA", False, False), ("CR-PLA @K1-all", "PLA", False, False))]


def test_stock_profile_for_the_printer():
    q2, plus5, den = ({"name": n} for n in ("Qidi Q2", "Qidi Plus 5", "Creality SPARKX i7 - Den"))
    abs_ = {"label": "1", "material": "ABS", "profile": "PolyLite ABS"}
    assert sp.parent_for(abs_, q2, STOCK) == ("PolyLite ABS @Qidi Q2 0.4 nozzle", "")          # not ticked, still used
    assert sp.parent_for(abs_, plus5, STOCK, False)[0] == "PolyLite ABS @Qidi X-Plus 5 0.4 nozzle"
    assert sp.parent_for(abs_, den, STOCK, False)[0] == "PolyLite ABS @System"
    assert sp.parent_for({"material": "PLA", "profile": "CR-PLA"}, den, STOCK, False)[0] == "CR-PLA @SPARKX i7-all"
    name, note = sp.parent_for({**abs_, "profile": "Gone ABS"}, q2, STOCK)
    assert name == "Generic ABS @Qidi Q2 0.4 nozzle" and "Gone ABS" in note
    assert sp.parent_for({"material": "ABS"}, q2, STOCK) == ("Generic ABS @Qidi Q2 0.4 nozzle", "")   # an older SpoolSwitch


def test_settings_from_spoolswitch_win():
    p = sp.build_preset({"spool_id": 1, "brand": "X", "name": "Y", "nozzle_temp": 200, "bed_temp": 60, "settings": {
        "nozzle_temperature": 245, "chamber_temperature": 0, "eng_plate_temp": 90, "post_process": 1}}, "PolyLite ABS @System")
    assert p["nozzle_temperature"] == ["245"] and p["chamber_temperature"] == ["0"] and p["eng_plate_temp"] == ["90"]
    assert "post_process" not in p and "hot_plate_temp" not in p
    assert "nozzle_temperature" not in sp.build_preset({"spool_id": 1, "settings": {}}, "PolyLite ABS @System")


def test_fan_and_flow():
    slot = {"spool_id": 1, "settings": {"fan_max_speed": 0, "filament_max_volumetric_speed": 4.5, "filament_flow_ratio": 0.97, "pressure_advance": 0.04,
                                          "enable_pressure_advance": 1, "nozzle_temperature_range_high": 220}}
    p = sp.build_preset(slot, "QIDI UltraPA")
    assert p["fan_max_speed"] == ["0"] and p["filament_max_volumetric_speed"] == ["4.5"]
    assert p["filament_flow_ratio"] == ["0.97"] and p["pressure_advance"] == ["0.04"] and p["enable_pressure_advance"] == ["1"]
    small = sp.build_preset(slot, "QIDI UltraPA", own_flow=False)
    assert not {"pressure_advance", "enable_pressure_advance"} & set(small) and small["nozzle_temperature_range_high"] == ["220"]
    assert small["fan_max_speed"] == ["0"] and "filament_max_volumetric_speed" not in small
    assert [sp.small_nozzle(v) for v in ("0.2", ["0.4"], "0.4,0.4", "0.6", "", None)] == [True, False, False, False, False, False]


def test_a_spool_printed_as_another_type():
    s = {"spool_id": 12, "brand": "3D-Fuel", "material": "PCTG", "name": "Pro Blue", "print_type": "PETG"}
    assert sp.preset_name(s) == "3D-Fuel Pro Blue PCTG (SS12)" and sp.build_preset(s, "Generic PCTG")["filament_type"] == ["PETG"]
    assert sp.preset_name({**s, "name": "Pro PCTG Blue"}) == "3D-Fuel Pro PCTG Blue (SS12)"
    s["print_type"] = None
    assert sp.preset_name(s) == "3D-Fuel Pro Blue (SS12)" and "filament_type" not in sp.build_preset(s, "Generic PCTG")


def test_keep_pctg_in_file_names(tmp_path):
    old = '{\n    "filename_format": "{plate_name}_{filament_type[initial_tool]}_{print_time}.gcode",\n    "name": "Mark – 0.20",\n    "notes": "{filament_type[initial_tool]}"\n}\n'
    process = tmp_path / "process"
    (process / "base").mkdir(parents=True)
    (process / "A.json").write_text(old, encoding="utf-8")
    (process / "base" / "B.json").write_text(old, encoding="utf-8")
    (process / "Other.json").write_text('{"filename_format": "{input_filename_base}.gcode"}')
    info = "sync_info = \nuser_id = 1\nsetting_id = X9\nbase_id = \nupdated_time = 1766900000\n"
    (process / "A.info").write_text(info)
    (process / "base" / "B.info").write_text(info.replace("X9", ""))                   # never uploaded
    assert sp.fix_file_names(tmp_path) == (["A", "B"], 0, 1)
    new = (process / "A.json").read_text(encoding="utf-8")
    assert json.loads(new)["filename_format"] == ("{plate_name}_{if filament_preset[initial_tool]=~/.*PCTG.*/}PCTG{else}"
                                                  "{filament_type[initial_tool]}{endif}_{print_time}.gcode")
    assert new.replace(sp.PCTG_IN_NAME, sp.TYPE_IN_NAME) == old                          # nothing else changed
    assert (process / "A.info").read_text() == info.replace("sync_info = ", "sync_info = update")      # the cloud version stays
    assert (process / "base" / "B.info").read_text() == info.replace("X9", "")
    backup, = (tmp_path / "spoolswitch_backups").iterdir()
    assert (backup / "process" / "A.json").read_text(encoding="utf-8") == old and (backup / "process" / "A.info").read_text() == info
    assert sp.fix_file_names(tmp_path) == ([], 2, 1) and not list(tmp_path.rglob("*.tmp"))


def test_sync_conflicts_left_by_0_4_4_are_repaired(tmp_path):
    info = "sync_info = {}\nuser_id = 1\nsetting_id = X9\nbase_id = B\nupdated_time = {}\n"
    was = tmp_path / "spoolswitch_backups" / "20261228-160000" / "process"
    (was / "base").mkdir(parents=True)
    (tmp_path / "process" / "base").mkdir(parents=True)
    now = {"held": ("", 101), "pulled": ("update", 101), "pushed": ("", 170), "base/root": ("", 101)}
    for name, (sync, at) in now.items():
        (was / f"{name}.info").write_text(info.format("", 100))
        (tmp_path / "process" / f"{name}.info").write_text(info.format(sync, at))
    (was / "deleted.info").write_text(info.format("", 100))
    assert sorted(sp.fix_conflicts(tmp_path)) == ["held", "pulled", "root"]
    read = lambda name: (tmp_path / "process" / f"{name}.info").read_text()
    assert read("held") == read("pulled") == read("base/root") == info.format("update", 100)
    assert read("pushed") == info.format("", 170) and not (tmp_path / "process" / "deleted.info").exists()
    assert sp.fix_conflicts(tmp_path) == []
    assert sp.undo_bump(info.format("", 101).replace("X9", "Y1"), info.format("", 100)) == info.format("", 101).replace("X9", "Y1")


def test_file_name_has_the_version():
    version = FILE.name.removeprefix("spoolswitch_slots_").removesuffix("_any.py")
    text = FILE.read_text(encoding="utf-8")
    assert f'# version = "{version}"' in text and f'"version": "{version}"' in text
