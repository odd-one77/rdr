"""JSON API used by the kiosk front end (and later by the phone view)."""
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import is_admin, live_tech
from ..db import get_db, get_setting, now_iso
from ..services import away, bolero, bolero_names, inventory, liveconfig, quotes, streams

router = APIRouter(prefix="/api")


def require_tech(request: Request) -> dict:
    # Each kiosk tab pins the site it was opened with, so two tabs in one browser
    # (two counters tested on one PC, or a tech who switched site in another tab)
    # keep pushing to their own mirror.
    pinned = request.headers.get("x-rdr-site")
    with get_db() as db:
        # A session whose tech or site has gone (deleted, switched off, reset, restore)
        # is no session: the kiosk answers a 401 by going back to the start screen.
        tech = live_tech(db, request, site_id=int(pinned) if pinned and pinned.isdigit() else None)
    if tech is None:
        raise HTTPException(status_code=401, detail="Pick a tech and site first")
    return tech


def require_desk(request: Request) -> dict:
    """A tech session at a desk that is not locked: Away from desk stops sign in and out on the server too,
    not only behind the overlay (a second browser or phone could otherwise carry on)."""
    tech = require_tech(request)
    with get_db() as db:
        if away.get(db, tech["site_id"]):
            raise HTTPException(status_code=423, detail="This desk is locked (away from desk). Unlock it with the admin password first.")
    return tech


def require_staff(request: Request) -> None:
    """A tech session or Admin: for figures nobody outside the desk needs."""
    if is_admin(request):
        return
    with get_db() as db:
        if live_tech(db, request) is None:
            raise HTTPException(status_code=401, detail="Pick a tech and site first")


@router.get("/ping")
def ping():
    """Open to everyone, also before the access code: tells a restarting page the server is back."""
    return {"ok": True}


def _row(r) -> Optional[dict]:
    return dict(r) if r is not None else None


# -- people -------------------------------------------------------------------

@router.get("/people/search")
def people_search(q: str = "", tech: dict = Depends(require_tech)):
    with get_db() as db:
        if not bolero_names.enabled():
            return {"results": [dict(r) for r in inventory.search_people(db, q)], "packs": []}
        found = {r["id"] for r in inventory.search_people(db, q)}
        by_pack, loose = bolero_names.search(db, q, found)
        packs = bolero_names.names()
        results = []
        for r in inventory.search_people(db, q, limit=12 + len(by_pack), extra_ids=[x["id"] for x in by_pack]):
            d = dict(r)
            d["bolero_name"] = bolero_names.label(r, packs)
            d["bolero_differs"] = bool(d["bolero_name"]) and not bolero_names.same_name(r["name"], d["bolero_name"])
            d["bolero_expected"] = bolero_names.pack_style(r["name"]) if d["bolero_differs"] else ""
            results.append(d)
        return {"results": results, "packs": loose}


@router.get("/people/{person_id}")
def person_detail(person_id: int, tech: dict = Depends(require_tech)):
    with get_db() as db:
        p = inventory.person_by_id(db, person_id)
        if p is None:
            raise HTTPException(404, "Unknown person")
        check = bolero_names.check(db, p) if bolero_names.enabled() else None
        flag = bolero_names.flag_only()
        return {
            "person": dict(p),
            "holdings": [dict(r) for r in inventory.person_holdings(db, person_id)],
            "assignments": [dict(r) for r in inventory.person_assignments(db, person_id)],
            "recent": [dict(r) for r in inventory.transactions(db, limit=15, person_id=person_id)],
            "name_check": None if flag else check,   # Ask: the tech chooses
            "name_flag": check if flag else None,    # Flag only: shown, never asked or renamed
        }


class BoleroNameChoice(BaseModel):
    use: bool
    pack_name: str = Field(min_length=1, max_length=64)


@router.post("/people/{person_id}/bolero-name")
def person_bolero_name(person_id: int, body: BoleroNameChoice, tech: dict = Depends(require_desk)):
    """The tech's answer when the name on the person's pack differs: use it, or keep the RDR name."""
    with get_db() as db:
        p = inventory.person_by_id(db, person_id)
        if p is None:
            raise HTTPException(404, "Unknown person")
        c = bolero_names.check(db, p)
        if c is None or c["pack_name"] != body.pack_name:
            raise HTTPException(409, "The names no longer differ. Search again.")
        if body.use:
            p = inventory.update_person(db, person_id, name=c["pack_name"])
        else:
            bolero_names.keep(db, person_id, c["pack_name"])
        return {"person": dict(p)}


class PersonIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    dept: str = Field("", max_length=120)
    role: str = Field("", max_length=120)
    phone: str = Field("", max_length=40)
    external_id: str = Field("", max_length=64)
    bolero_id: str = Field("", max_length=16)


@router.post("/people")
def person_create(body: PersonIn, tech: dict = Depends(require_desk)):
    if not body.name.strip():
        raise HTTPException(400, "Name cannot be empty")
    with get_db() as db:
        if body.external_id.strip():
            dup = db.execute("SELECT id FROM people WHERE external_id = ?", (body.external_id.strip(),)).fetchone()
            if dup:
                raise HTTPException(409, "That unique ID is already used")
        p = inventory.create_person(db, body.name, body.dept, body.role, body.phone, body.external_id, bolero_id=body.bolero_id)
        return {"person": dict(p)}


class PersonUpdate(BaseModel):
    name: str | None = Field(None, max_length=120)
    dept: str | None = Field(None, max_length=120)
    role: str | None = Field(None, max_length=120)
    phone: str | None = Field(None, max_length=40)
    external_id: str | None = Field(None, max_length=64)
    bolero_id: str | None = Field(None, max_length=16)
    allocation: str | None = Field(None, max_length=200)


@router.post("/people/{person_id}")
def person_update(person_id: int, body: PersonUpdate, tech: dict = Depends(require_desk)):
    """Quick edit from the kiosk: name, department, role, phone, IDs."""
    with get_db() as db:
        if inventory.person_by_id(db, person_id) is None:
            raise HTTPException(404, "Unknown person")
        if body.name is not None and not body.name.strip():
            raise HTTPException(400, "Name cannot be empty")
        if body.external_id and db.execute("SELECT 1 FROM people WHERE external_id = ? AND id <> ?", (body.external_id.strip(), person_id)).fetchone():
            raise HTTPException(409, "That unique ID is already used")
        p = inventory.update_person(db, person_id, **body.model_dump())
        return {"person": dict(p)}


# -- devices ------------------------------------------------------------------

@router.get("/devices/search")
def device_search(q: str = "", tech: dict = Depends(require_tech)):
    with get_db() as db:
        return {"results": [dict(r) for r in inventory.search_devices(db, q)]}


@router.get("/devices/lookup")
def device_lookup(si: str, tech: dict = Depends(require_tech)):
    with get_db() as db:
        d = inventory.device_by_si(db, si)
        if d is None:
            return {"found": False, "si": inventory.norm_si(si)}
        return {"found": True, "device": dict(d)}


@router.get("/types")
def types(tech: dict = Depends(require_tech)):
    with get_db() as db:
        return {"types": [dict(r) for r in db.execute("SELECT * FROM device_types WHERE active = 1 ORDER BY sort_order, name")]}


class QuickDevice(BaseModel):
    si: str = Field(min_length=1, max_length=64)
    type_id: int
    label: str = Field("", max_length=120)
    site_specific: bool = False


@router.post("/devices/quick")
def device_quick(body: QuickDevice, tech: dict = Depends(require_desk)):
    if not inventory.norm_si(body.si):
        raise HTTPException(400, "SI number cannot be empty")
    with get_db() as db:
        if not db.execute("SELECT 1 FROM device_types WHERE id = ? AND active = 1", (body.type_id,)).fetchone():
            raise HTTPException(400, "Unknown device type")
        if inventory.device_by_si(db, body.si):
            raise HTTPException(409, "Device already exists")
        d = inventory.quick_create_device(
            db, body.si, body.type_id, body.label, tech, site_id=tech["site_id"] if body.site_specific else None
        )
        return {"device": dict(d)}


class StatusIn(BaseModel):
    status: str
    reason: str = Field("", max_length=200)
    note: str = Field("", max_length=1000)
    keep_holder: bool = False


@router.post("/devices/{device_id}/status")
def device_status(device_id: int, body: StatusIn, tech: dict = Depends(require_desk)):
    with get_db() as db:
        try:
            return inventory.mark_status(db, device_id, body.status, tech, body.reason, body.note, body.keep_holder)
        except ValueError as e:
            raise HTTPException(400, str(e))


# -- transactions -------------------------------------------------------------

class SignOut(BaseModel):
    person_id: int
    device_ids: list[int] = Field(max_length=500)
    force_ids: list[int] = Field([], max_length=500)
    collector_id: int | None = None   # someone picking up on the person's behalf


@router.post("/signout")
def signout(body: SignOut, tech: dict = Depends(require_desk)):
    with get_db() as db:
        try:
            results = inventory.sign_out(db, body.device_ids, body.person_id, tech, set(body.force_ids), collector_id=body.collector_id)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"results": results, "summary": inventory.summary(db, tech["site_id"])}


class SignIn(BaseModel):
    device_ids: list[int] = Field(max_length=500)


@router.post("/signin")
def signin(body: SignIn, tech: dict = Depends(require_desk)):
    with get_db() as db:
        results = inventory.sign_in(db, body.device_ids, tech)
        return {"results": results, "summary": inventory.summary(db, tech["site_id"])}


class SwapIn(BaseModel):
    old_device_id: int
    new_si: str = Field(max_length=64)
    reason: str = Field("damaged", max_length=200)
    note: str = Field("", max_length=1000)
    old_status: str = "damaged"


@router.post("/swap")
def swap(body: SwapIn, tech: dict = Depends(require_desk)):
    with get_db() as db:
        new = inventory.device_by_si(db, body.new_si)
        if new is None:
            raise HTTPException(404, f"Replacement {inventory.norm_si(body.new_si)} is not in the database")
        try:
            return inventory.swap(db, body.old_device_id, new["id"], tech, body.reason, body.note, body.old_status)
        except ValueError as e:
            raise HTTPException(400, str(e))


@router.get("/summary", dependencies=[Depends(require_staff)])
def summary(request: Request, scope: str = "site"):
    with get_db() as db:
        tech = live_tech(db, request)
        site_id = tech["site_id"] if (tech and scope == "site") else None
        return {"site": inventory.summary(db, site_id), "all": inventory.summary(db, None)}


@router.get("/recent", dependencies=[Depends(require_staff)])
def recent(request: Request, limit: int = 25, scope: str = "site"):
    with get_db() as db:
        tech = live_tech(db, request)
        site_id = tech["site_id"] if (tech and scope == "site") else None
        rows = inventory.transactions(db, limit=max(1, min(limit, 200)), site_id=site_id)
        return {"transactions": [dict(r) for r in rows]}


@router.get("/bolero/pack/{number}")
def bolero_pack(number: str, tech: dict = Depends(require_tech)):
    return bolero.pack_info(number)


@router.post("/bolero/pack/{number}/identify")
def bolero_identify(number: str, tech: dict = Depends(require_desk)):
    try:
        return bolero.identify(number)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/config")
def config(tech: dict = Depends(require_tech)):
    """Everything the kiosk shows from settings, plus a version that changes on any edit."""
    with get_db() as db:
        out = liveconfig.for_kiosk(db, tech["tech_id"], tech["site_id"])
        out["away"] = away.get(db, tech["site_id"])
        return out


# -- away from desk --------------------------------------------------------------

class AwayIn(BaseModel):
    minutes: Optional[int] = None
    until: str = ""
    note: str = ""


class Unlock(BaseModel):
    password: str = ""


@router.get("/away")
def away_get(tech: dict = Depends(require_tech)):
    with get_db() as db:
        return {"away": away.get(db, tech["site_id"])}


@router.post("/away")
def away_start(body: AwayIn, tech: dict = Depends(require_tech)):
    with get_db() as db:
        t = db.execute("SELECT display_name FROM techs WHERE id = ?", (tech["tech_id"],)).fetchone()
        try:
            a = away.start(db, tech["site_id"], minutes=body.minutes, until_hm=body.until, note=body.note, tech_name=t["display_name"] if t else "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"away": a}


@router.post("/away/unlock")
def away_unlock(request: Request, body: Unlock, tech: dict = Depends(require_tech)):
    from .. import security
    from ..auth import check_admin_password
    origin = security.origin_from(request)
    wait = security.limiter.wait("admin password", origin)
    if wait:
        raise HTTPException(429, security.wait_text(wait))
    with get_db() as db:
        if not check_admin_password(db, body.password):
            security.limiter.fail("admin password", origin)
            raise HTTPException(403, "Wrong admin password")
        security.limiter.ok("admin password", origin)
        away.clear(db, tech["site_id"])
    return {"ok": True}


# -- mirror -------------------------------------------------------------------

class KioskState(BaseModel):
    state: dict


def _clean(value, depth: int = 0, key: str = ""):
    """What the kiosk shows on its mirror, reduced to plain short values. The mirror is open to anyone
    who can see the screen, so nothing a kiosk sends may turn into markup or styling there."""
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {str(k)[:40]: _clean(v, depth + 1, str(k)) for k, v in list(value.items())[:60]}
    if isinstance(value, list):
        return [_clean(v, depth + 1, key) for v in value[:300]]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if abs(value) < 1e15 else None
    text = str(value)[:300]
    if key == "faceplate":
        return inventory.clean_hex(text)
    return text


def clean_state(state: dict) -> dict:
    out = _clean(state) or {}
    result = out.get("result")
    if isinstance(result, dict):
        result["kind"] = "out" if result.get("kind") == "out" else "in"
    return out


@router.post("/kiosk/state")
def kiosk_state(body: KioskState, tech: dict = Depends(require_tech)):
    body.state = clean_state(body.state)
    with get_db() as db:
        t = db.execute("SELECT display_name FROM techs WHERE id = ?", (tech["tech_id"],)).fetchone()
        body.state["tech_name"] = t["display_name"] if t else None
        body.state["tech_id"] = tech["tech_id"]
        db.execute(
            "INSERT INTO kiosk_state (site_id, state_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(site_id) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at",
            (tech["site_id"], json.dumps(body.state), now_iso()),
        )
    return {"ok": True}


@router.get("/mirror/{site_id}")
def mirror_state(site_id: int):
    with get_db() as db:
        row = db.execute("SELECT * FROM kiosk_state WHERE site_id = ?", (site_id,)).fetchone()
        event = db.execute("SELECT * FROM event WHERE id = 1").fetchone()
        sayings = [{"text": ln.strip(), "credit": ""} for ln in (get_setting(db, "mirror_sayings") or "").splitlines() if ln.strip()]
        sayings += [{"text": q["text"], "credit": q["credit"]} for q in quotes.selected(get_setting(db, "movie_quotes"))]
        state = json.loads(row["state_json"]) if row else {}
        age = None
        if row:
            from datetime import datetime
            try:
                age = int((datetime.now() - datetime.fromisoformat(row["updated_at"])).total_seconds())
            except ValueError:
                age = None
        if age is not None and age > 15 * 60 and (state.get("person") or state.get("basket")):
            state = {"tech_name": state.get("tech_name"), "tech_id": state.get("tech_id")}   # the kiosk went quiet; fall back to the splash
        if state.get("tech_id"):
            t = db.execute("SELECT display_name FROM techs WHERE id = ?", (state["tech_id"],)).fetchone()
            if t:
                state["tech_name"] = t["display_name"]   # renamed techs show up on the mirror straight away
        return {
            "config": liveconfig.for_mirror(db, site_id),
            "away": away.get(db, site_id),
            "state": state,
            "updated_at": row["updated_at"] if row else None,
            "age": age,
            "event": dict(event) if event else {},
            "summary": inventory.summary(db, site_id),
            "greeting": {
                "title": get_setting(db, "mirror_title") or "Welcome to RDR",
                "sayings": sayings,
                "prompt": get_setting(db, "mirror_prompt") or "Please give your name and role to {tech}",
            },
        }


@router.get("/stream/{site_id}/ping")
def stream_ping(site_id: int):
    """The mirror calls this every few seconds while it shows the PGM feed."""
    with get_db() as db:
        site = db.execute("SELECT rtsp_url FROM sites WHERE id = ?", (site_id,)).fetchone()
        transcode = get_setting(db, "stream_transcode") == "1"
    if not site or not site["rtsp_url"]:
        return {"running": False, "error": "No feed address set for this site"}
    kind = streams.classify_feed(site["rtsp_url"])
    if kind not in streams.RELAY_KINDS:
        return {"running": False, "kind": kind, "error": "This feed does not need the relay"}
    return streams.ensure_running(site_id, site["rtsp_url"], transcode or kind != "rtsp")
