"""Import flexibility: sheets, header rows, content sniffing, remembered columns, per-article types, merging types."""
import io

import pytest
from openpyxl import Workbook

from app.services import importer


@pytest.fixture(scope="module", autouse=True)
def admin(client):
    client.post("/start", data={"tech_id": 1, "site_id": 1})
    if "Set the admin password" in client.get("/admin/login").text:
        client.post("/admin/login", data={"password": "test1234", "confirm": "test1234"})
    else:
        client.post("/admin/login", data={"password": "test1234"})


def _upload(client, kind, name, data, mime="text/csv"):
    loc = client.post(f"/admin/import/{kind}", files={"file": (name, data, mime)}).headers["location"]
    return loc, loc.rsplit("/", 1)[1]


def _map(client, loc, token):
    m = importer.load_staged(token)["mapping"]
    client.post(loc, data={f"map_{k}": ("" if v is None else str(v)) for k, v in m.items()})
    return importer.load_staged(token)


def test_best_sheet_and_header_below_a_title():
    wb = Workbook()
    wb.active.title = "Cover"
    wb.active.append(["Crew list, Summer show"])
    ws = wb.create_sheet("Crew")
    ws.append(["Summer show crew"]); ws.append(["Printed 1 May"]); ws.append([])
    ws.append(["Nachname", "Vorname", "Abteilung", "Handy"])
    ws.append(["Morgan", "Alex", "Sound", "+44 7700 900123"])
    b = io.BytesIO(); wb.save(b)
    staged = importer.stage_upload("people", "crew.xlsx", b.getvalue())
    try:
        assert staged["sheet"] == "Crew" and staged["headers"][:2] == ["Nachname", "Vorname"]
        m = staged["mapping"]
        assert (m["last_name"], m["first_name"], m["dept"], m["phone"]) == (0, 1, 2, 3)
    finally:
        importer.discard(staged["token"])


def test_columns_found_by_content_and_surname_first_names():
    rows = [["Alex Morgan", "x", "+44 7700 900111"], ["Sam Lee", "y", "07700 900222"], ["Kim Park", "z", "+49 151 2345678"]]
    m = {f: None for f, _ in importer.KINDS["people"]["fields"]}
    importer.sniff_columns("people", m, rows)
    assert m["name"] == 0 and m["phone"] == 2
    d = {f: None for f, _ in importer.KINDS["devices"]["fields"]}
    importer.sniff_columns("devices", d, [["Pack", "@si44000001"], ["Pack", "si44000002"]])
    assert d["si"] == 1
    assert importer._person_row(["Morgan, Alex"], {"name": 0})["name"] == "Alex Morgan"
    assert importer._person_row(["Alex Morgan"], {"name": 0})["name"] == "Alex Morgan"


def test_column_choices_are_remembered_for_the_same_layout(client):
    csv = b"Kit,Code\nRadio,si45000001\n"
    loc, token = _upload(client, "devices", "a.csv", csv)
    client.post(loc, data={"map_si": "1", "map_type": "0"})
    importer.discard(token)
    loc, token = _upload(client, "devices", "b.csv", b"Kit,Code\nRadio,si45000002\n")
    st = importer.load_staged(token)
    assert st["remembered"] and st["mapping"]["si"] == 1 and st["mapping"]["type"] == 0
    importer.discard(token)


def test_review_sets_types_per_article_and_learns_them(client):
    csv = ("Inventory No,Article\n"
           "@si46000001,\"Riedel RSP-2318 Smartpanel, 2 headset connectors\"\n"
           "@si46000002,\"Riedel RSP-2318 Smartpanel, 2 headset connectors\"\n"
           "@si46000003,\"Riedel BL-BPK-1006-19 Bolero Beltpack, DECT\"\n"
           "@si46000004,Mystery Widget\n").encode()
    loc, token = _upload(client, "devices", "kit.csv", csv)
    st = _map(client, loc, token)
    groups = {g["desc"]: g for g in importer.type_groups(st["plan"]["items"])}
    panel = next(g for k, g in groups.items() if "smartpanel" in k.lower())
    widget = next(g for k, g in groups.items() if "widget" in k.lower())
    assert not panel["detected"] and panel["rows"] == panel["with_si"] == 2
    page = client.get(f"/admin/import/s/{token}/review").text
    assert f'name="grp_{panel["key"]}"' in page
    client.post(f"/admin/import/s/{token}/commit", data={"action": "commit", f"grp_{panel['key']}": "new", f"grpnew_{panel['key']}": "Smartpanel",
                                                         f"grpremember_{panel['key']}": "1", f"grp_{widget['key']}": "skip"})
    client.post("/start", data={"tech_id": 1, "site_id": 1})
    assert client.get("/api/devices/lookup?si=si46000001").json()["device"]["type_name"] == "Smartpanel"
    assert client.get("/api/devices/lookup?si=si46000003").json()["device"]["type_name"] == "Bolero Beltpack"
    assert not client.get("/api/devices/lookup?si=si46000004").json()["found"]
    client.post("/admin/login", data={"password": "test1234"})
    # learnt: the next list with that article reads it as a Smartpanel straight away
    loc, token = _upload(client, "devices", "kit2.csv", b"Inventory No,Article\n@si46000009,\"Riedel RSP-2318 Smartpanel, 2 headset connectors\"\n")
    st = _map(client, loc, token)
    item = st["plan"]["items"][0]
    assert item["action"] == "create" and item["data"]["type"] == "Smartpanel"
    importer.discard(token)


def test_merge_moves_devices_and_words(client):
    from app.db import get_db
    client.post("/admin/types", data={"name": "Panel Old", "short_code": "PO", "sort_order": "100", "match_words": "old panel"})
    with get_db() as db:
        old = db.execute("SELECT id FROM device_types WHERE name = 'Panel Old'").fetchone()["id"]
        new = db.execute("SELECT id FROM device_types WHERE name = 'Smartpanel'").fetchone()["id"]
        db.execute("INSERT INTO devices (si, type_id, label, status, created_at, updated_at) VALUES ('SI47000001', ?, 'P1', 'in', '', '')", (old,))
    r = client.post(f"/admin/types/{old}", data={"action": "merge", "move_to": str(new), "name": "Panel Old"})
    assert "merged" in r.headers["location"]
    with get_db() as db:
        assert db.execute("SELECT type_id FROM devices WHERE si = 'SI47000001'").fetchone()[0] == new
        assert db.execute("SELECT 1 FROM device_types WHERE id = ?", (old,)).fetchone() is None
        words = db.execute("SELECT match_words FROM device_types WHERE id = ?", (new,)).fetchone()[0]
    assert "old panel" in words and "panel old" in words
