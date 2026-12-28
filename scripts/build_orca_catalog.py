"""Rebuild app/orca_catalog.json from OrcaSlicer's own profiles (run by hand when OrcaSlicer is updated).

    git clone --depth 1 -b v2.5.5 https://github.com/OrcaSlicer/OrcaSlicer.git
    python scripts/build_orca_catalog.py OrcaSlicer 2.5.5

The file lists each stock filament profile by its name without the printer part ("PolyLite ABS"), its brand and type,
and its main temperatures, fan speeds and max flow: on the QIDI printers, on the SPARKX i7, and in the any-printer library.
"""
import json
import sys
from pathlib import Path

OUT = Path(__file__).parent.parent / "app" / "orca_catalog.json"
MAKERS = {"qidi": ("Qidi", ("Qidi Q2 0.4 nozzle", "Qidi X-Plus 5 0.4 nozzle")),
          "creality": ("Creality", ("Creality SPARKX i7 0.4 nozzle",))}
VALUES = {"first": "nozzle_temperature_initial_layer", "nozzle": "nozzle_temperature", "smooth": "hot_plate_temp",
          "textured": "textured_plate_temp", "chamber": "chamber_temperature",
          "fan_min": "fan_min_speed", "fan_max": "fan_max_speed", "flow": "filament_max_volumetric_speed"}


def load(folder: Path) -> dict[str, dict]:
    found = {}
    for file in sorted(folder.glob("filament/**/*.json")):
        d = json.loads(file.read_text(encoding="utf-8"))
        d["chamber_temperature"] = d.pop("chamber_temperatures", d.get("chamber_temperature"))   # OrcaSlicer reads both
        found[d["name"]] = {k: v for k, v in d.items() if v is not None}
    return found


def resolve(presets: dict[str, dict], name: str) -> dict:
    d = presets.get(name)
    return {} if d is None else {**resolve(presets, d.get("inherits", "")), **d}


def first(value) -> str:
    return str(value[0] if isinstance(value, list) and value else value or "")


def values(d: dict) -> dict[str, int | float]:
    out = {}
    for short, key in VALUES.items():
        text = first(d.get(key))
        if text.replace(".", "", 1).isdigit():
            out[short] = round(float(text)) if short != "flow" or float(text).is_integer() else float(text)
    return out


def main(source: str, version: str) -> None:
    root = Path(source) / "resources" / "profiles"
    library = load(root / "OrcaFilamentLibrary")
    profiles: dict[str, dict] = {}

    def add(presets: dict, name: str, where: str) -> None:
        d = resolve(presets, name)
        base = name.split(" @")[0].strip()
        entry = profiles.setdefault(base, {"vendor": first(d.get("filament_vendor")), "type": first(d.get("filament_type"))})
        entry.setdefault(where, values(d))

    for name, d in library.items():
        if d.get("instantiation") == "true" and not resolve(library, name).get("compatible_printers"):
            add(library, name, "any")
    for kind, (folder, printers) in MAKERS.items():
        presets = {**library, **load(root / folder)}
        for printer in printers:                      # the first printer's values are the ones shown
            for name, d in presets.items():
                if name not in library and d.get("instantiation") == "true" \
                        and printer in (resolve(presets, name).get("compatible_printers") or []):
                    add(presets, name, kind)
    OUT.write_text(json.dumps({"orcaslicer": version, "profiles": dict(sorted(profiles.items()))}, ensure_ascii=False,
                              separators=(",", ":")).replace('},"', '},\n"') + "\n", encoding="utf-8")
    print(len(profiles), "profiles")


if __name__ == "__main__":
    main(*sys.argv[1:3])
