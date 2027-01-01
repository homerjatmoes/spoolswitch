"""Stock OrcaSlicer profiles: matching, chamber, overrides, saving."""
import json

import pytest

from app import stock
from tests.conftest import mk_spool

RULES = stock.load_rules()


def pick(brand, material, name, kind):
    return stock.match(mk_spool(1, brand, material, name, "000000"), kind, RULES)[0]


@pytest.mark.parametrize("brand,material,name,qidi,i7", [
    ("Polymaker", "PLA", "Panchroma Matte Sakura", "Panchroma PLA Matte", "Panchroma PLA Matte"),      # the brand's own
    ("Polymaker", "ABS", "Gray", "PolyLite ABS", "PolyLite ABS"),
    ("Overture", "PLA Matte", "White", "Overture Matte PLA", "Overture Matte PLA"),
    ("MarsWork", "PLA", "Matte Clay", "Bambu PLA Matte", "Bambu PLA Matte"),                           # Mark's stand-ins
    ("MarsWork", "PLA", "Red", "Bambu PLA Basic", "Bambu PLA Basic"),
    ("MarsWork", "PETG", "Red", "QIDI PETG Basic", "CR-PETG"),
    ("SOLEYIN", "PLA", "White", "Bambu PLA Basic", "Soleyin Ultra PLA"),
    ("SOLEYIN", "PLA", "Matte White", "Bambu PLA Matte", "CR-PLA Matte"),
    ("SOLEYIN", "PETG", "White", "QIDI PETG Basic", "Soleyin Basic PETG"),
    ("Inland", "PLA", "Silk Gold", "Bambu PLA Silk", "CR-Silk"),
    ("Inland", "PLA", "Marble", "Bambu PLA Marble", "Hyper Marble"),
    ("Inland", "ABS", "Black", "PolyLite ABS", "PolyLite ABS"),
    ("Inland", "TPU", "95A Black", "Generic TPU 95A", "Generic TPU"),
    ("QIDI", "TPU", "95A-HF Black", "QIDI TPU 95A-HF", "Generic TPU"),
    ("Creality", "TPU", "CR-TPU Black", "Generic TPU 95A", "CR-TPU"),
    ("Inland", "ASA", "Black", "QIDI ASA", "Generic ASA"),
    ("Inland", "PETG", "Carbon Fiber Black", "QIDI PETG-CF", "Hyper PETG-CF"),
    ("Creality", "PLA", "Hyper PLA White", "Bambu PLA Basic", "Hyper PLA"),
    ("Hatchbox", "PLA", "Black", "HATCHBOX PLA", "CR-PLA"),                                             # only tuned for QIDI
    ("Inland", "Mystery", "Black", None, None)])
def test_match(brand, material, name, qidi, i7):
    assert (pick(brand, material, name, "qidi"), pick(brand, material, name, "creality")) == (qidi, i7)


def test_every_rule_names_a_real_profile():
    for kind in stock.KINDS:
        tables = [RULES["unknown"][kind], *(b[kind] for b in RULES["brands"].values() if kind in b)]
        for names in (v for t in tables for e in t.values() for v in e.values()):
            for n in names if isinstance(names, list) else [names]:
                assert stock.available(n, kind), (kind, n)


def test_chamber_and_overrides():
    def settings(brand, material, kind="qidi", **filament):
        s = mk_spool(1, brand, material, "Black", "000000")
        s["filament"].update(filament)
        return stock.orca_settings(s, kind, stock.match(s, kind, RULES)[0], RULES)
    assert settings("Polymaker", "ASA") == {"chamber_temperature": 55}         # an any-printer profile has none
    assert settings("Polymaker", "ABS") == {}                                  # its QIDI version has 60 already
    assert settings("Polymaker", "ASA", "creality") == {}                      # the i7 can't heat its chamber
    assert settings("Inland", "PLA") == {}
    own = settings("Polymaker", "ASA", settings_extruder_temp=245, settings_bed_temp=95,
                   extra={"orca_nozzle_first": "250", "orca_bed_textured": "100", "orca_chamber": "0", "orca_chamber_on": "true"})
    assert own == {"chamber_temperature": 0, "activate_chamber_temp_control": 1, "nozzle_temperature": 245,
                   "nozzle_temperature_initial_layer": 250, "hot_plate_temp": 95, "hot_plate_temp_initial_layer": 95,
                   "textured_plate_temp": 100, "textured_plate_temp_initial_layer": 100}


def test_own_rules_are_laid_over(tmp_path):
    (tmp_path / "orca_rules.yaml").write_text("unknown: {qidi: {PETG: {any: Bambu PETG HF}}}\nchamber: {ABS-GF: 50}\n")
    r = stock.load_rules(tmp_path)
    assert r["unknown"]["qidi"]["PETG"] == {"any": "Bambu PETG HF"} and r["unknown"]["qidi"]["ABS"] and r["chamber"]["ABS"] == 55
    (tmp_path / "orca_rules.yaml").write_text("just text")
    assert stock.load_rules(tmp_path) == RULES


def test_slots_page_and_saving(client, world, settings):
    for i, s in world.spools.items():
        s["filament"]["id"] = i * 10
    slot = client.get("/api/orca/slots").json()["printers"][0]
    assert slot["type"] == "qidi" and slot["slots"][0]["profile"] == "PolyLite PETG" and slot["slots"][0]["settings"] == {}
    rows = {r["id"]: r for r in client.get("/api/orca/profiles").json()["filaments"]}
    assert rows[50]["qidi"]["profile"] == "PolyLite ABS" and rows[50]["qidi"]["temps"]["chamber"] == 60
    assert not world.filament_fields                                                                 # looking writes nothing

    post = lambda *items: client.post("/api/orca/profiles", json=list(items))
    r = post({"id": 10, "profiles": {"qidi": "QIDI PETG Tough"}, "settings": {"orca_bed_smooth": 75}}).json()
    assert r["written"] == 1 and json.loads((settings.data_dir / "backups" / r["backup"]).read_text())[0]["id"] == 10
    assert world.spools[1]["filament"]["extra"] == {"orca_profile_qidi": '"QIDI PETG Tough"', "orca_bed_smooth": "75"}
    slot = client.get("/api/orca/slots").json()["printers"][0]["slots"][0]
    assert slot["profile"] == "QIDI PETG Tough" and slot["profile_from"] == "saved" and slot["settings"]["hot_plate_temp"] == 75
    post({"id": 10, "profiles": {"qidi": None}, "settings": {"orca_bed_smooth": None}})
    assert world.spools[1]["filament"]["extra"] == {}
    assert post({"id": 10, "profiles": {"qidi": "CR-PLA"}}).status_code == 400                         # an i7 profile
    assert post({"id": 10, "settings": {"orca_chamber": 300}}).status_code == 400
    assert client.get("/orca").status_code == 200


def test_pctg_prints_as_petg_on_the_qidis():
    kind = lambda material, name, k="qidi": stock.print_type({"filament": {"material": material, "name": name}}, k)
    assert kind("PCTG", "Blue") == kind("Pro PCTG", "Carbon Black") == "PETG" and kind("PCTG-CF", "Black") == "PETG-CF"
    assert kind("PCTG", "Blue", "creality") is kind("PETG", "Blue") is kind("PC", "Clear") is kind("PVA", "Natural") is None


def test_fans_and_flow():
    def settings(**extra):
        s = {"id": 1, "filament": {"vendor": {"name": "Overture"}, "material": "PA Easy", "name": "Nylon Black"}}
        s["filament"]["extra"] = {k: str(v) for k, v in extra.items()}
        return stock.orca_settings(s, "qidi", "QIDI UltraPA", RULES)
    stock_fan = stock.values("QIDI UltraPA", "qidi")
    off = settings(orca_fan_max=0, orca_flow="4.5")
    assert off["fan_min_speed"] == off["fan_max_speed"] == 0 and all(off[k] == 0 for k in stock.OTHER_FANS)
    assert off["filament_max_volumetric_speed"] == 4.5
    assert settings(orca_fan_max=0, orca_fan_overhang=30)["overhang_fan_speed"] == 30       # asked for, so kept
    assert settings(orca_fan_max=100) == {"fan_max_speed": 100, "fan_min_speed": stock_fan["fan_min"]}
    assert settings(orca_fan_min=90, orca_fan_max=40)["fan_min_speed"] == 40
    assert settings(orca_fan_min=100)["fan_max_speed"] == 100
    assert not any("fan" in k for k in settings(orca_flow=4))
    wood = settings(orca_ratio="0.97", orca_pa="0.04", orca_nozzle_max=220)
    assert wood["filament_flow_ratio"] == 0.97 and wood["pressure_advance"] == 0.04 and wood["enable_pressure_advance"] == 1
    assert wood["nozzle_temperature_range_high"] == 220 and "enable_pressure_advance" not in settings(orca_flow=4)


def test_saving_flow(client, world):
    world.spools[1]["filament"]["id"] = 10
    post = lambda **s: client.post("/api/orca/profiles", json=[{"id": 10, "settings": s}])
    assert post(orca_flow=4.5, orca_fan_max=0).json()["written"] == 1
    assert world.spools[1]["filament"]["extra"] == {"orca_flow": "4.5", "orca_fan_max": "0"}
    assert world.filament_fields["orca_flow"]["field_type"] == "float" and world.filament_fields["orca_fan_max"]["unit"] == "%"
    row = next(r for r in client.get("/api/orca/profiles").json()["filaments"] if r["id"] == 10)
    assert row["qidi"]["temps"]["flow"] == 4.5 and row["qidi"]["temps"]["fan_max"] == 0
    assert post(orca_flow=0).status_code == 400 and post(orca_ratio=97).status_code == 400 and post(orca_pa=4).status_code == 400 and post(orca_fan_max=101).status_code == 400
