"""PGM feeds on the hub's grid.

A site's camera is on the site's own network, out of the hub's reach, so while someone has the hub's grid
open the site node makes a small copy of each feed (360p, about 0.5 Mbit/s, see streams.ensure_running with
preview=True) and sends its HLS segments to the hub over the node API. Nothing is sent while nobody watches.

Hub side:  watch() when the grid asks, wanted() for the node, store() for what it sends, serve with file().
Node side: a thread that asks the hub every few seconds which of its sites to send, and sends them.
"""
from __future__ import annotations

import re
import shutil
import threading
import time
from pathlib import Path
from typing import Optional

from ..config import HUB_DIR

PGM_DIR = HUB_DIR / "pgm"
WATCH_SECONDS = 30          # a grid open in a browser asks every 10 s
FRESH_SECONDS = 15          # a feed whose playlist has not changed for this long is shown as stopped
KEEP_SECONDS = 300          # folders of feeds nobody sent for this long are removed
SEGMENT_MAX = 4 * 1024 * 1024
PLAYLIST_MAX = 16 * 1024
_SEG = re.compile(r"seg\d{5,8}\.ts")
_NAME = re.compile(r"(seg\d{5,8}\.ts|index\.m3u8)")

_lock = threading.Lock()
_watched: dict[int, float] = {}            # event id -> last time a grid showed it
_updated: dict[tuple[int, int], float] = {}  # (event id, site id) -> last playlist from the node


# -- hub ----------------------------------------------------------------------------

def watch(event_ids) -> None:
    now = time.time()
    with _lock:
        for eid in event_ids:
            _watched[int(eid)] = now
    _prune(now)


def wanted(eid: int) -> bool:
    with _lock:
        return time.time() - _watched.get(int(eid), 0) < WATCH_SECONDS


def valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name or ""))


def _dir(eid: int, sid: int) -> Path:
    return PGM_DIR / str(int(eid)) / str(int(sid))


def store(eid: int, sid: int, name: str, data: bytes) -> None:
    """Keep one segment or the playlist a node sent. The playlist comes after its segments; segments
    it no longer lists are removed then, so a feed never holds more than a few seconds."""
    if not valid_name(name):
        raise ValueError("Bad file name")
    limit = PLAYLIST_MAX if name == "index.m3u8" else SEGMENT_MAX
    if len(data) > limit:
        raise ValueError("Too large")
    d = _dir(eid, sid)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (name + ".part")
    tmp.write_bytes(data)
    tmp.replace(d / name)
    if name == "index.m3u8":
        listed = set(_SEG.findall(data.decode("ascii", "replace")))
        for f in d.glob("seg*.ts"):
            if f.name not in listed:
                f.unlink(missing_ok=True)
        with _lock:
            _updated[(int(eid), int(sid))] = time.time()


def live(eid: int, sid: int) -> bool:
    with _lock:
        t = _updated.get((int(eid), int(sid)), 0)
    return time.time() - t < FRESH_SECONDS and (_dir(eid, sid) / "index.m3u8").exists()


def file(eid: int, sid: int, name: str) -> Optional[Path]:
    if not valid_name(name):
        return None
    p = _dir(eid, sid) / name
    return p if p.is_file() else None


def drop(eid: int) -> None:
    """An event that was deleted, released or handed to another node keeps no old pictures."""
    shutil.rmtree(PGM_DIR / str(int(eid)), ignore_errors=True)
    with _lock:
        for k in [k for k in _updated if k[0] == int(eid)]:
            _updated.pop(k, None)


def _prune(now: float) -> None:
    with _lock:
        stale = [k for k, t in _updated.items() if now - t > KEEP_SECONDS]
        for k in stale:
            _updated.pop(k, None)
        for k in [k for k, t in _watched.items() if now - t > KEEP_SECONDS]:
            _watched.pop(k, None)
    for k in stale:
        shutil.rmtree(_dir(*k), ignore_errors=True)


# -- node ---------------------------------------------------------------------------

ASK_SECONDS = 5      # how often an idle node asks whether the hub wants its feeds
SEND_SECONDS = 1     # how often it looks for new segments while the hub watches

_stop = threading.Event()
_thread: Optional[threading.Thread] = None


def _relay_sites() -> dict[int, str]:
    """This node's sites whose feed needs the relay (cameras and capture cards), by id."""
    from ..db import get_db
    from . import streams
    with get_db() as db:
        rows = db.execute("SELECT id, rtsp_url FROM sites WHERE active = 1 AND rtsp_url IS NOT NULL AND rtsp_url != ''").fetchall()
    return {int(r["id"]): r["rtsp_url"] for r in rows if streams.classify_feed(r["rtsp_url"]) in streams.RELAY_KINDS}


def send_once(eid: int, sent: dict[int, set]) -> list[int]:
    """Ask the hub which sites it wants, keep their small copies running and send what is new.
    Returns the sites being sent. ``sent`` remembers segment names already sent, per site."""
    import json
    from . import node, streams
    _, _, data = node.call("GET", "/hub/api/pgm")
    want = json.loads(data or b"{}")
    if want.get("event_id") != eid or not want.get("send"):
        sent.clear()
        return []
    sites = _relay_sites()
    sending = list(sites)
    for sid in list(sent):
        if sid not in sending:
            sent.pop(sid, None)
    for sid in sending:
        streams.ensure_running(sid, sites[sid], preview=True)
        d = streams._site_dir(streams._key(sid, True))
        try:
            playlist = (d / "index.m3u8").read_bytes()
        except OSError:
            continue   # ffmpeg is still starting
        listed = _SEG.findall(playlist.decode("ascii", "replace"))
        done = sent.setdefault(sid, set())
        ok = True
        for name in listed:
            if name in done:
                continue
            try:
                node.call("PUT", f"/hub/api/pgm/{eid}/{sid}/{name}", (d / name).read_bytes(), "application/octet-stream", timeout=10)
                done.add(name)
            except OSError:
                ok = False   # ffmpeg removed it meanwhile; the playlist will move on
                break
        if ok:
            node.call("PUT", f"/hub/api/pgm/{eid}/{sid}/index.m3u8", playlist, "application/vnd.apple.mpegurl", timeout=10)
        done.intersection_update(listed)
    return sending


def _loop() -> None:
    from . import node
    sent: dict[int, set] = {}
    while not _stop.is_set():
        busy = False
        try:
            eid = node.settings()["event_id"]
            if node.running() and isinstance(eid, int):
                busy = bool(send_once(eid, sent))
        except Exception:  # noqa: BLE001  hub away or busy: ask again later
            sent.clear()
        _stop.wait(SEND_SECONDS if busy else ASK_SECONDS)


def start() -> None:
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_loop, daemon=True, name="rdr-pgm")
        _thread.start()


def stop() -> None:
    _stop.set()
