import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

JS = Path(__file__).parent.parent / "app/static/td1s.js"


@pytest.fixture
def olive(world):
    f = world.spools[1]["filament"]
    f["id"] = 10
    return f


def save(client, **body):
    return client.post("/api/measure", json={"id": 10, **body})


def test_saves_td_and_color_and_undoes_them(client, world, olive):
    r = save(client, td=3.7, color="#66704e")
    assert r.status_code == 200 and olive["color_hex"] == "66704E"
    assert olive["extra"] == {"td": "3.7", "td_measured": json.dumps(time.strftime("%Y-%m-%d"))}
    assert world.filament_fields["td"]["field_type"] == "float"
    row = client.get("/api/measure").json()["filaments"][0]
    assert row["td"] == 3.7 and row["colors"] == ["#66704E"] and row["measured"] and row["spools"] == [1]
    assert save(client, **r.json()["before"]).status_code == 200
    assert olive["color_hex"] == "000000" and olive["extra"] == {}


def test_only_what_is_sent_is_written(client, olive):
    save(client, td=5)
    assert olive["color_hex"] == "000000"
    save(client, color="112233")
    assert olive["color_hex"] == "112233" and olive["extra"]["td"] == "5.0"


def test_td_field_made_by_the_import_as_text(client, world, olive):
    world.filament_fields["td"] = {"name": "TD", "field_type": "text"}
    olive["extra"] = {"td": '"4.2"'}
    r = save(client, td=3.7)
    assert olive["extra"]["td"] == '"3.7"' and world.filament_fields["td"]["name"] == "TD"
    assert r.json()["before"] == {"td": 4.2, "measured": None}


def test_see_through_and_multicolor(client, olive):
    olive["color_hex"] = "FF000080"
    r = save(client, color="EE1111")
    assert olive["color_hex"] == "EE111180"
    save(client, **r.json()["before"])
    assert olive["color_hex"] == "FF000080"
    olive.update(color_hex=None, multi_color_hexes="FF0000,00FF00")
    assert save(client, color="EE1111").status_code == 400 and save(client, td=2).status_code == 200


def test_refuses_nonsense(client, world, olive):
    for bad in ({}, {"td": 0}, {"td": 900}, {"color": "red"}):
        assert save(client, **bad).status_code == 400
    assert client.post("/api/measure", json={"id": 99, "td": 1}).status_code == 404
    world.sm_down = True
    assert save(client, td=1).status_code == 502
    assert client.get("/measure").status_code == 200


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_reading_lines():
    js = JS.read_text() + """
    console.log(JSON.stringify([
      ['5856212600,,,,3.7,7A2938', '18745663328,,,,0.7,243539', '1,,,,0.4,#aabbcc ', 'clearScreen', 'display,3.7,1,2', '1,,,,,7A2938', '1,,,,x,7A2938', '1,,,,3.7,7A29'].map(TD1S.parse),
      TD1S.middle([{td: 3.6, color: '102030'}, {td: 90, color: 'FFFFFF'}, {td: 3.8, color: '122232'}]),
      TD1S.middle([{td: 1, color: '000000'}, {td: 2, color: '0000FF'}]), TD1S.middle([])]))"""
    lines, three, two, none = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert lines == [{"td": 3.7, "color": "7A2938"}, {"td": 0.7, "color": "243539"}, {"td": 0.4, "color": "AABBCC"}] + [None] * 5
    assert three == {"td": 3.8, "color": "122232"} and two == {"td": 1.5, "color": "000080"} and none is None
