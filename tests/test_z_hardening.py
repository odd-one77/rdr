"""Security sweep (December 2026): each test pins one fixed issue so it stays fixed."""
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import security


@pytest.fixture(autouse=True)
def desk(client):
    security.limiter.reset()
    client.post("/start", data={"tech_id": 1, "site_id": 1})
    page = client.get("/admin/login").text
    if "Set the admin password" in page:
        client.post("/admin/login", data={"password": "test1234", "confirm": "test1234"})
    else:
        client.post("/admin/login", data={"password": "test1234"})
    if client.get("/api/summary").json()["all"]["totals"]["total"] == 0:
        client.post("/admin/settings/demo")
    yield
    security.limiter.reset()


def _in_device(db_filter="d.status = 'in'"):
    from app.db import get_db
    with get_db() as db:
        return dict(db.execute(f"SELECT d.id, d.si FROM devices d WHERE {db_filter} ORDER BY d.id LIMIT 1").fetchone())


# -- exports ----------------------------------------------------------------------

def test_csv_cells_cannot_become_formulas():
    from app.services.safecsv import cell
    assert cell('=HYPERLINK("http://x","y")') == '\'=HYPERLINK("http://x","y")'
    assert cell("@SUM(A1)") == "'@SUM(A1)" and cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert cell("-2+3+cmd|'/C calc'!A0").startswith("'")
    assert cell("+44 7700 900123") == "+44 7700 900123" and cell("-12.5") == "-12.5"   # phone numbers stay readable
    assert cell("Alex") == "Alex" and cell(5) == 5


def test_export_neutralises_a_name_typed_at_the_desk(client):
    p = client.post("/api/people", json={"name": '=HYPERLINK("http://evil","x")', "dept": "Łódź 王"}).json()["person"]
    d = _in_device()
    client.post("/api/signout", json={"person_id": p["id"], "device_ids": [d["id"]]})
    csv_text = client.get("/admin/reports?format=csv&report=outstanding").text
    assert '"\'=HYPERLINK' in csv_text and '",=HYPERLINK' not in csv_text
    r = client.get(f"/admin/people/{p['id']}/report?format=csv")   # a name outside Latin-1 used to give a 500
    assert r.status_code == 200 and "filename*=UTF-8''" in r.headers["content-disposition"]
    client.post("/api/signin", json={"device_ids": [d["id"]]})


# -- sign in and out --------------------------------------------------------------

def test_same_device_twice_in_one_request_counts_once(client):
    d = _in_device()
    p = client.post("/api/people", json={"name": "Twice Tapped"}).json()["person"]
    out = client.post("/api/signout", json={"person_id": p["id"], "device_ids": [d["id"], d["id"]]}).json()["results"]
    assert [r["outcome"] for r in out] == ["issued"]
    back = client.post("/api/signin", json={"device_ids": [d["id"], d["id"]]}).json()["results"]
    assert [r["outcome"] for r in back] == ["returned"]


def test_two_desks_signing_out_one_device_at_once(client, monkeypatch):
    """The read of the device's status and the write happen under one lock: only one desk issues it."""
    from app.services import inventory
    d = _in_device()
    a = client.post("/api/people", json={"name": "Desk One Person"}).json()["person"]
    b = client.post("/api/people", json={"name": "Desk Two Person"}).json()["person"]
    real = inventory.devices_by_ids

    def slow(db, ids):
        rows = real(db, ids)
        import time
        time.sleep(0.4)   # both desks read before either writes, unless the read is inside the lock
        return rows
    monkeypatch.setattr(inventory, "devices_by_ids", slow)
    out = {}

    def go(pid):
        out[pid] = client.post("/api/signout", json={"person_id": pid, "device_ids": [d["id"]]}).json()["results"][0]["outcome"]
    ts = [threading.Thread(target=go, args=(pid,)) for pid in (a["id"], b["id"])]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(out.values()) == ["conflict", "issued"]
    monkeypatch.undo()
    client.post("/api/signin", json={"device_ids": [d["id"]]})


def test_away_lock_is_enforced_by_the_server(client):
    h = {"X-RDR-Site": "1"}
    d = _in_device()
    client.post("/api/away", json={"minutes": 5}, headers=h)
    try:
        r = client.post("/api/signin", json={"device_ids": [d["id"]]}, headers=h)
        assert r.status_code == 423 and "locked" in r.json()["detail"]
        assert client.post("/api/people", json={"name": "While Away"}, headers=h).status_code == 423
        assert client.get("/api/devices/search?q=SI", headers=h).status_code == 200   # looking is still fine
    finally:
        assert client.post("/api/away/unlock", json={"password": "test1234"}, headers=h).status_code == 200
    assert client.post("/api/signin", json={"device_ids": [d["id"]]}, headers=h).status_code == 200


def test_input_is_checked(client):
    types = client.get("/api/types").json()["types"]
    assert client.post("/api/devices/quick", json={"si": "@", "type_id": types[0]["id"]}).status_code == 400
    assert client.post("/api/devices/quick", json={"si": "SI-NEW-1", "type_id": 99999}).status_code == 400
    assert client.post("/api/people", json={"name": "   "}).status_code == 400
    assert client.post("/api/people", json={"name": "x" * 500}).status_code == 422
    assert len(client.get("/api/recent?limit=-1").json()["transactions"]) <= 1
    assert client.get("/admin/devices?type_id=abc").status_code == 400            # not a 500


# -- admin session --------------------------------------------------------------------

def test_logout_ends_the_session_on_the_server(client):
    from fastapi.testclient import TestClient
    from app.auth import ADMIN_COOKIE
    from app.main import app
    copied = client.cookies.get(ADMIN_COOKIE)
    other = TestClient(app, follow_redirects=False)   # someone holding a copy of the cookie
    other.cookies.set(ADMIN_COOKIE, copied)
    assert other.get("/admin").status_code == 200
    assert client.get("/admin/logout").status_code == 303 and client.get("/admin").status_code == 200   # a link cannot log out
    assert client.post("/admin/logout").status_code == 303
    assert other.get("/admin").status_code == 303   # the copy no longer works
    client.post("/admin/login", data={"password": "test1234"})   # the next tests share this client
    assert client.get("/admin").status_code == 200


def test_parallel_guesses_do_not_skip_the_lockout():
    origin = security.Origin(peer="10.9.9.9", client="10.9.9.9", proxied=False, remote=False, https=False, host="rdr", proxy_listed=False)
    let_through = [security.limiter.wait("admin password", origin) for _ in range(20)]   # none answered yet
    assert let_through.count(0) == security.Limiter.FREE


def test_hub_admin_pages_count_as_admin():
    assert security._admin_path("/admin") and security._admin_path("/hub") and security._admin_path("/hub/nodes")
    assert not security._admin_path("/hub/api/hello") and not security._admin_path("/hub/pick")
    assert not security._admin_path("/hub/events/3/open") and not security._admin_path("/administrator")


# -- files ----------------------------------------------------------------------------

def test_restore_cannot_write_outside_uploads_or_change_the_update_source(client, tmp_path):
    from app.config import DATA_DIR, load_config, save_config
    from app.services import backup
    cfg = load_config(); cfg["github_repo"] = "odd-one77/rdr"; save_config(cfg)
    name, blob = backup.create()
    target = tmp_path / "PWNED.txt"
    src, out = zipfile.ZipFile(io.BytesIO(blob)), io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for i in src.infolist():
            data = src.read(i)
            if i.filename == "config.json":
                c = json.loads(data); c["github_repo"] = "attacker/evil"; data = json.dumps(c).encode()
            zf.writestr(i, data)
        zf.writestr("uploads/" + str(target), b"x")
        zf.writestr("uploads/../../escape.txt", b"x")
        zf.writestr("uploads/sub/dir.png", b"x")
    backup.restore(out.getvalue(), restore_config=True)
    assert not target.exists() and not (DATA_DIR.parent / "escape.txt").exists()
    assert load_config()["github_repo"] == "odd-one77/rdr"


def test_event_file_zip_bomb_is_refused(tmp_path):
    from app.services import eventfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("rdr.db", b"")
        zf.writestr("uploads/event-logo.png", b"\0" * (eventfile.MAX_LOGO + 1))
    with pytest.raises(ValueError, match="unpacked size"):
        eventfile.unpack(out.getvalue(), tmp_path / "x.db")


def test_spreadsheet_formatted_to_the_last_row_imports_quickly():
    import time
    import openpyxl
    from app.services import importer
    wb = openpyxl.Workbook(); ws = wb.active
    ws["A1"], ws["B1"], ws["A2"], ws["B2"] = "SI", "Type", "SI-1", "Bolero"
    ws.cell(5000, 1000, "stray"); ws["XFD1048576"] = "end"
    b = io.BytesIO(); wb.save(b)
    t = time.time()
    raw, fills, _ = importer.parse_file("list.xlsx", b.getvalue())
    assert time.time() - t < 5 and raw[:2] == [["SI", "Type"], ["SI-1", "Bolero"]]


# -- Bolero ---------------------------------------------------------------------------

def test_bolero_addresses_and_paths():
    from app.services import bolero
    assert bolero._is_private("10.115.2.21") and bolero._is_private("192.168.1.5:8080") and bolero._is_private("127.0.0.1:9")
    for bad in ("127.attacker.example", "8.8.8.8", "169.254.169.254", "172.32.0.1", "10.0.0.1@evil.example"):
        assert not bolero._is_private(bad), bad
    assert not bolero._charger_locate("POST", "chargers/../bp/3/locate", {"active": 1})
    assert not bolero._pack_locate("POST", "bp/3/../locate", {"active": 1})


def test_bolero_never_follows_a_redirect():
    from app.services import bolero
    hits = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(302); self.send_header("Location", "http://127.0.0.1:9/elsewhere"); self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    with pytest.raises(Exception, match="Redirect refused"):
        bolero._request(f"127.0.0.1:{srv.server_port}", "nodeStatus")
    srv.server_close()
    assert hits == ["/rest/nodeStatus"]


# -- memory and disk caps -----------------------------------------------------------

def test_wrong_password_tables_stay_bounded(monkeypatch):
    monkeypatch.setattr(security.Limiter, "MAX_KEYS", 200)
    lim = security.Limiter()
    for i in range(1000):   # a flood of made-up addresses
        o = security.Origin(peer=f"10.1.{i // 250}.{i % 250}", client=f"10.1.{i // 250}.{i % 250}", proxied=False,
                            remote=False, https=False, host="rdr", proxy_listed=False)
        lim.wait("admin password", o)
        lim.fail("admin password", o)
    assert len(lim._fails) <= 200 and len(lim._pending) <= 200
    assert lim.wait("admin password", o) == 0   # the newest address is still counted, not locked by others


def test_backup_upload_is_kept_on_disk_and_old_ones_removed(client):
    from app.config import IMPORT_DIR
    from app.services import backup
    _, blob = backup.create()
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    stale = IMPORT_DIR / "backup-oldupload.zip"
    stale.write_bytes(b"left from yesterday")
    r = client.post("/admin/backup/inspect", files={"file": ("b.zip", blob, "application/zip")})
    assert r.status_code == 303 and "token=" in r.headers["location"]
    assert not stale.exists() and len(list(IMPORT_DIR.glob("backup-*.zip"))) == 1
    assert client.get(r.headers["location"]).status_code == 200
    r = client.post("/admin/backup/inspect", files={"file": ("bad.zip", b"not a zip", "application/zip")})
    assert "err=" in r.headers["location"] and not list(IMPORT_DIR.glob("backup-*.zip"))


def test_logs_are_trimmed(tmp_path):
    from app.launcher import trim_log
    log = tmp_path / "server.log"
    with open(log, "a") as writer:   # the server keeps writing in append mode
        writer.write("x" * 2000); writer.flush()
        trim_log(log, 1000)
        writer.write("after\n"); writer.flush()
    assert log.read_text() == "after\n" and (tmp_path / "server.log.1").stat().st_size == 2000


def test_ffmpeg_log_is_trimmed(monkeypatch, tmp_path):
    from app.services import streams
    monkeypatch.setattr(streams, "_log_path", lambda sid: tmp_path / f"ffmpeg-{sid}.log")
    monkeypatch.setattr(streams, "LOG_MAX", 1000)
    (tmp_path / "ffmpeg-1.log").write_text("frame dropped\n" * 500 + "last warning\n")
    streams._trim_log(1)
    text = (tmp_path / "ffmpeg-1.log").read_text()
    assert len(text) < 1000 and "last warning" in text
