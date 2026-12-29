"""A real hub (separate server, own data folder) and this test app as a site node (invented data only)."""
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


@pytest.fixture(scope="module")
def hub_server():
    data = tempfile.mkdtemp(prefix="rdr-hub-")
    port = _free_port()
    env = dict(os.environ, RDR_DATA_DIR=data, RDR_ROLE="hub")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-proxy-headers"],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(url + "/api/ping", timeout=1).status_code < 500:
                break
        except httpx.HTTPError:
            time.sleep(0.1)
    hc = httpx.Client(base_url=url, follow_redirects=False, timeout=20)
    hc.post("/admin/login", data={"password": "hub-pass-1", "confirm": "hub-pass-1"})
    yield url, hc, Path(data)
    proc.terminate(); proc.wait(10)


def _admin(client):
    page = client.get("/admin/login").text
    if "Set the admin password" in page:
        client.post("/admin/login", data={"password": "test1234", "confirm": "test1234"})
    else:
        client.post("/admin/login", data={"password": "test1234"})


def test_hub_pages_and_event(hub_server):
    url, hc, data = hub_server
    assert hc.get("/hub").status_code == 200
    r = hc.post("/hub/events/new", data={"name": "Harbour Festival", "show_name": "Day 1", "starts_on": "2027-06-01"})
    assert r.status_code == 303 and "/hub/events/" in r.headers["location"]
    eid = int(re.search(r"/hub/events/(\d+)", r.headers["location"]).group(1))
    assert "Harbour Festival" in hc.get(f"/hub/events/{eid}").text
    # open the event: the normal admin pages now work on its database
    r = hc.get(f"/hub/events/{eid}/open")
    assert r.status_code == 303
    assert "Harbour Festival" in hc.get("/admin/event").text
    hc.post("/admin/sites", data={"name": "North gate", "stock_mode": "shared"})
    hc.post("/admin/settings/demo")
    hc.post("/admin/event", data={"name": "Harbour Festival", "show_name": "Day 1"})   # the demo renames the event
    assert (data / "hub" / "events" / str(eid) / "rdr.db").exists()
    # a second event starts from the first one's setup and devices, all back in stock
    r = hc.post("/hub/events/new", data={"name": "Harbour Festival Two", "copy_from": str(eid), "copy_setup": "1", "copy_devices": "1"})
    eid2 = int(re.search(r"/hub/events/(\d+)", r.headers["location"]).group(1))
    page = hc.get("/hub").text
    assert "Harbour Festival Two" in page and "North gate" in page
    hc.get(f"/hub/events/{eid2}/open")
    assert "North gate" in hc.get("/admin/event").text
    # without an event picked, a kiosk goes to the picker
    fresh = httpx.Client(base_url=url, follow_redirects=False)
    assert fresh.get("/").headers["location"] == "/hub/pick"
    assert "Harbour Festival" in fresh.get("/hub/pick").text


@pytest.fixture()
def keep_node_data():
    """This test replaces the test app's data with the hub's; put it back for the tests after it."""
    from app.config import DB_PATH
    from app.services import eventfile, node
    saved = Path(tempfile.mkdtemp()) / "saved.db"
    eventfile.copy_db(DB_PATH, saved)
    yield
    node.stop(); node.forget()
    eventfile.replace_live(DB_PATH, saved)


def test_node_runs_event_and_syncs(hub_server, client, keep_node_data):
    url, hc, data = hub_server
    from app.services import node
    from app.db import get_db
    r = hc.post("/hub/nodes", data={"name": "Gate node"})
    assert r.status_code == 200 and "location" not in r.headers   # the key is shown in the page, never put in a URL
    key = re.search(r"(rdrn_[A-Za-z0-9_-]+)", r.text).group(1)
    eid = int(re.search(r'href="/hub/events/(\d+)"><b>Harbour Festival</b>', hc.get("/hub").text).group(1))

    _admin(client)
    assert client.post("/admin/hub/link", data={"url": url, "key": key}).status_code == 303
    page = client.get("/admin/hub?check=1").text
    assert "Harbour Festival" in page and "Gate node" in page
    r = client.post("/admin/hub/take", data={"event_id": eid, "confirm": "1"})
    assert "err=" not in r.headers["location"], r.headers["location"]
    node.stop()   # the test drives each round itself
    with get_db() as db:
        assert db.execute("SELECT name FROM event").fetchone()[0] == "Harbour Festival"
        assert db.execute("SELECT 1 FROM sites WHERE name = 'North gate'").fetchone()
    # the hub copy can no longer be scanned
    hc.get(f"/hub/events/{eid}/open")
    assert hc.post("/api/people", json={"name": "Nobody"}).status_code == 409
    assert "Gate node" in hc.get("/hub").text

    # a change here reaches the hub
    with get_db() as db:
        db.execute("INSERT INTO people (name, created_at, updated_at) VALUES ('Rowan Ashby', '2027-06-01 09:00:00', '2027-06-01 09:00:00')")
    st = node.sync_once()
    assert not st.get("last_error"), st
    assert "Rowan Ashby" in hc.get("/admin/people?q=Rowan").text
    assert node.badge()["online"]

    # the hub edits a person while the link is up: merged here without asking
    hc.post("/admin/people/new", data={"name": "Sloane Whitby", "dept": "Catering"})
    st = node.sync_once()
    assert not st.get("pending") and not st.get("last_error"), st
    with get_db() as db:
        assert db.execute("SELECT 1 FROM people WHERE name = 'Sloane Whitby'").fetchone()

    # the link drops; both sides change; on reconnect the admin is asked
    good = node.load_config()["hub_url"]
    cfg = node.load_config(); cfg["hub_url"] = "http://127.0.0.1:1"; node.save_config(cfg)
    st = node.sync_once()
    assert st.get("offline_since")
    with get_db() as db:
        db.execute("INSERT INTO people (name, created_at, updated_at) VALUES ('Offline Person', '2027-06-01 10:00:00', '2027-06-01 10:00:00')")
    hc.post("/admin/people/new", data={"name": "Hub Person", "dept": "Office"})
    cfg = node.load_config(); cfg["hub_url"] = good; node.save_config(cfg)
    st = node.sync_once()
    assert st.get("pending") and st["pending"]["kind"] == "reconnect", st
    page = client.get("/admin/hub").text
    assert "Back in touch with the ROC" in page and "from this node" in page and "from the ROC" in page
    assert "Back in touch" in client.get("/admin").text   # the banner on every admin page

    r = client.post("/admin/hub/decide", data={"choice": "merge"})
    assert "msg=Merged" in r.headers["location"], r.headers["location"]
    node.stop()
    with get_db() as db:
        names = {r[0] for r in db.execute("SELECT name FROM people")}
    assert {"Offline Person", "Hub Person", "Rowan Ashby", "Sloane Whitby"} <= names
    people = hc.get("/admin/people").text
    assert "Offline Person" in people and "Hub Person" in people
    # the hub kept a copy before each node copy replaced its own
    assert "Before a node copy" in hc.get(f"/hub/events/{eid}").text

    # pull: the hub's copy replaces this node's
    hc.post("/admin/people/new", data={"name": "Only On Hub"})
    with get_db() as db:
        db.execute("INSERT INTO people (name, created_at, updated_at) VALUES ('Only On Node', '2027-06-01 11:00:00', '2027-06-01 11:00:00')")
    node._update(offline_since="2027-06-01 11:00:00")
    st = node.sync_once()
    assert st["pending"]["kind"] == "reconnect"
    client.post("/admin/hub/decide", data={"choice": "pull"})
    node.stop()
    with get_db() as db:
        names = {r[0] for r in db.execute("SELECT name FROM people")}
        assert db.execute("SELECT value FROM settings WHERE key = 'admin_password_hash'").fetchone()   # the node's password survives
    assert "Only On Hub" in names and "Only On Node" not in names

    # hand back: the hub can scan again
    client.post("/admin/hub/handback")
    assert hc.post("/api/people", json={"name": "Nobody"}).status_code != 409
    client.post("/admin/hub/forget")
    assert node.badge() is None


def test_node_api_needs_a_key(hub_server):
    url, hc, data = hub_server
    anon = httpx.Client(base_url=url)
    assert anon.get("/hub/api/hello").status_code == 401
    assert anon.get("/hub/api/hello", headers={"Authorization": "Bearer rdrn_wrong"}).status_code == 401
    assert anon.get("/hub").status_code in (303, 401)


def test_hub_gives_each_node_its_event(hub_server, client, keep_node_data):
    """The hub assigns events; a node loads its own by itself, switches when given another, and can
    read no other event."""
    url, hc, data = hub_server
    from app.services import node
    from app.db import get_db
    first = int(re.search(r"/hub/events/(\d+)", hc.post("/hub/events/new", data={"name": "Quay Concert"}).headers["location"]).group(1))
    second = int(re.search(r"/hub/events/(\d+)", hc.post("/hub/events/new", data={"name": "Pier Parade"}).headers["location"]).group(1))
    key_a = re.search(r"(rdrn_[A-Za-z0-9_-]+)", hc.post("/hub/nodes", data={"name": "Quay node"}).text).group(1)
    key_b = re.search(r"(rdrn_[A-Za-z0-9_-]+)", hc.post("/hub/nodes", data={"name": "Spare node"}).text).group(1)
    nodes_page = hc.get("/hub/nodes").text
    nid_a = int(re.search(r'/hub/nodes/(\d+)/assign" *>\s*<select[^>]*aria-label="Event for Quay node"', nodes_page).group(1))
    nid_b = int(re.search(r'/hub/nodes/(\d+)/assign" *>\s*<select[^>]*aria-label="Event for Spare node"', nodes_page).group(1))

    assert "msg=" in hc.post(f"/hub/nodes/{nid_a}/assign", data={"event_id": first}).headers["location"]
    # one event, one node
    assert "err=" in hc.post(f"/hub/nodes/{nid_b}/assign", data={"event_id": first}).headers["location"]

    # the other node can neither see nor read nor take an event given to someone else
    other = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key_b}"})
    assert all(e["id"] != first for e in other.get("/hub/api/hello").json()["events"])
    assert other.get(f"/hub/api/events/{first}/copy").status_code == 403
    assert other.post(f"/hub/api/events/{first}/take").status_code == 409

    # the node links and loads its event with no choice made on site
    _admin(client)
    client.post("/admin/hub/link", data={"url": url, "key": key_a})
    node.stop()
    st = node.sync_once()
    assert not st.get("last_error"), st
    assert node.settings()["event_id"] == first
    with get_db() as db:
        assert db.execute("SELECT name FROM event").fetchone()[0] == "Quay Concert"
        db.execute("INSERT INTO people (name, created_at, updated_at) VALUES ('Tamsin Quay', '2027-07-01 09:00:00', '2027-07-01 09:00:00')")

    # given another event: the final copy of the first goes to the hub, then the second loads
    hc.post(f"/hub/nodes/{nid_a}/assign", data={"event_id": second})
    st = node.sync_once()
    assert not st.get("last_error"), st
    assert node.settings()["event_id"] == second
    hc.get(f"/hub/events/{first}/open")
    assert "Tamsin Quay" in hc.get("/admin/people?q=Tamsin").text   # nothing lost
    assert "Quay node" not in re.search(r"Quay Concert.*?</tr>", hc.get("/hub").text, re.S).group(0)   # released
    with get_db() as db:
        assert db.execute("SELECT name FROM event").fetchone()[0] == "Pier Parade"

    # no event: the node hands back and stays put
    hc.post(f"/hub/nodes/{nid_a}/assign", data={"event_id": ""})
    st = node.sync_once()
    assert not st.get("last_error") and node.settings()["event_id"] is None, st
    assert node.sync_once().get("last_error") in (None, "")
    assert node.settings()["event_id"] is None
    client.post("/admin/hub/forget")


def test_hub_grid_shows_each_site_and_its_pgm(hub_server, client, keep_node_data, monkeypatch):
    """The grid lists every site with its counts; a node sends its camera feed only while the grid is open,
    only for its own event, and the camera's address never reaches the page."""
    import sqlite3
    url, hc, data = hub_server
    from app.services import node, pgm, streams
    eid = int(re.search(r"/hub/events/(\d+)", hc.post("/hub/events/new", data={"name": "Lantern Walk"}).headers["location"]).group(1))
    hc.get(f"/hub/events/{eid}/open")
    hc.post("/admin/sites", data={"name": "East pier", "stock_mode": "shared", "rtsp_url": "rtsp://viewer:cam-secret-9@cam.invalid/live"})
    con = sqlite3.connect(data / "hub" / "events" / str(eid) / "rdr.db")
    sid = con.execute("SELECT id FROM sites WHERE name = 'East pier'").fetchone()[0]
    con.close()
    key = re.search(r"(rdrn_[A-Za-z0-9_-]+)", hc.post("/hub/nodes", data={"name": "Pier node"}).text).group(1)
    nid = int(re.search(r'/hub/nodes/(\d+)/assign" *>\s*<select[^>]*aria-label="Event for Pier node"', hc.get("/hub/nodes").text).group(1))
    hc.post(f"/hub/nodes/{nid}/assign", data={"event_id": eid})
    _admin(client)
    client.post("/admin/hub/link", data={"url": url, "key": key})
    node.stop()
    assert not node.sync_once().get("last_error")
    assert node.settings()["event_id"] == eid

    # stand-in for ffmpeg: a playlist and two segments in the preview folder
    def fake_preview(site_id, feed_url, transcode=False, preview=False):
        assert preview and "cam.invalid" in feed_url
        d = streams._site_dir(streams._key(site_id, True))
        for n in ("seg00001.ts", "seg00002.ts"):
            (d / n).write_bytes(b"\x47" * 188 * 10)
        (d / "index.m3u8").write_text("#EXTM3U\n#EXTINF:2.0,\nseg00001.ts\n#EXTINF:2.0,\nseg00002.ts\n")
        return {"running": True}
    monkeypatch.setattr(streams, "ensure_running", fake_preview)

    # nobody watching: nothing is sent
    pgm._watched.clear()
    assert pgm.send_once(eid, {}) == []

    page = hc.get("/hub/grid")
    assert page.status_code == 200 and "East pier" in page.text and "Lantern Walk" in page.text
    assert "cam-secret-9" not in page.text and "cam.invalid" not in page.text
    sent: dict = {}
    assert sid in pgm.send_once(eid, sent)
    assert sent[sid] == {"seg00001.ts", "seg00002.ts"}
    tile = hc.get("/hub/grid/status").json()["tiles"][f"{eid}-{sid}"]
    assert tile["live"] and tile["node"] == "Pier node"
    r = hc.get(f"/hub/pgm/{eid}/{sid}/index.m3u8")
    assert r.status_code == 200 and "seg00002.ts" in r.text
    assert hc.get(f"/hub/pgm/{eid}/{sid}/seg00001.ts").status_code == 200
    # the feed needs the admin login
    assert httpx.get(f"{url}/hub/pgm/{eid}/{sid}/index.m3u8").status_code != 200

    # only the node running the event may send, and only segment and playlist names
    me = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key}"})
    assert me.put(f"/hub/api/pgm/{eid}/{sid}/evil.sh", content=b"x").status_code == 400
    key_b = re.search(r"(rdrn_[A-Za-z0-9_-]+)", hc.post("/hub/nodes", data={"name": "Stray node"}).text).group(1)
    stray = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {key_b}"})
    assert stray.put(f"/hub/api/pgm/{eid}/{sid}/seg00009.ts", content=b"x").status_code == 403
    assert stray.get("/hub/api/pgm").json() == {"event_id": None, "send": False}

    # a newer playlist drops the segments it no longer lists
    d = streams._site_dir(streams._key(sid, True))
    (d / "seg00003.ts").write_bytes(b"\x47" * 188)
    (d / "index.m3u8").write_text("#EXTM3U\n#EXTINF:2.0,\nseg00002.ts\n#EXTINF:2.0,\nseg00003.ts\n")
    monkeypatch.setattr(streams, "ensure_running", lambda *a, **k: {"running": True})
    pgm.send_once(eid, sent)
    assert hc.get(f"/hub/pgm/{eid}/{sid}/seg00001.ts").status_code == 404
    assert hc.get(f"/hub/pgm/{eid}/{sid}/seg00003.ts").status_code == 200


def test_delete_event_without_archiving(hub_server):
    """Any event can be deleted unless a node is running it; the folder is kept aside, not erased."""
    import sqlite3
    url, hc, data = hub_server
    eid = int(re.search(r"/hub/events/(\d+)", hc.post("/hub/events/new", data={"name": "Scratch Event"}).headers["location"]).group(1))
    con = sqlite3.connect(data / "hub" / "hub.db")
    con.execute("UPDATE hub_events SET node_id = 999 WHERE id = ?", (eid,)); con.commit()
    r = hc.post(f"/hub/events/{eid}/delete")
    assert "err=" in r.headers["location"] and hc.get(f"/hub/events/{eid}").status_code == 200
    con.execute("UPDATE hub_events SET node_id = NULL WHERE id = ?", (eid,)); con.commit(); con.close()
    assert ">Delete<" in hc.get(f"/hub/events/{eid}").text
    hc.get(f"/hub/events/{eid}/open")                 # deleting the event that is open in this browser
    r = hc.post(f"/hub/events/{eid}/delete")
    assert r.status_code == 303
    assert r.headers["location"].startswith("/hub?") and hc.get(f"/hub/events/{eid}").status_code == 404
    assert not (data / "hub" / "events" / str(eid)).exists()
    assert any(p.name.startswith(f"event-{eid}-") for p in (data / "hub" / "deleted").iterdir())


def test_roc_and_event_are_separate(hub_server):
    """Inside an event: only the event's pages and one way back. The ROC's pages never work inside an event."""
    url, hc, data = hub_server
    eid = int(re.search(r"/hub/events/(\d+)", hc.post("/hub/events/new", data={"name": "Inside Show"}).headers["location"]).group(1))
    hc.get(f"/hub/events/{eid}/open")
    inside = hc.get("/admin/people").text
    assert "Inside Show" in inside and 'href="/hub/leave"' in inside and 'href="/hub/grid"' not in inside
    roc = hc.get("/hub").text                          # the event is still open, but this is the ROC's page
    assert 'href="/hub/grid"' in roc and 'href="/admin/people"' not in roc and 'href="/hub/leave"' not in roc
    r = hc.get("/hub/leave")
    assert r.headers["location"] == "/hub" and 'rdr_event=""' in r.headers.get("set-cookie", "")
    hc.cookies.delete("rdr_event")
    assert hc.get("/admin/people").headers["location"] == "/hub"   # no event open: back to the overview
