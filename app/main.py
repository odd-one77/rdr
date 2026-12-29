"""FastAPI application factory and shared template helpers."""
from __future__ import annotations

import socket
import sqlite3
import sys
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__
from .auth import is_admin, live_tech
from .config import APP_DIR, UPLOAD_DIR, ensure_dirs, is_hub, load_config
from .db import ACTION_LABELS, get_db, init_db
from .services import barcode

templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.globals["version"] = __version__
templates.env.globals["on_windows"] = sys.platform.startswith("win")
templates.env.globals["ACTION_LABELS"] = ACTION_LABELS
templates.env.filters["barcode"] = barcode.svg


def _when(ts: str | None) -> str:
    """'2026-12-29 14:17:06' as '14:17' today, '29 Dec 14:17' this year, else '29 Dec 2025'."""
    try:
        t = datetime.fromisoformat(str(ts))
    except ValueError:
        return ts or ""
    now = datetime.now()
    if t.date() == now.date():
        return t.strftime("%H:%M")
    return f"{t.day} {t:%b %H:%M}" if t.year == now.year else f"{t.day} {t:%b %Y}"


templates.env.filters["when"] = _when


def lan_addresses() -> list[str]:
    """Best-effort list of LAN IPs so techs know where to point phones / mirror screens."""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                ips.add(ip)
    except socket.gaierror:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


MOBILE_MARKERS = ("iphone", "ipod", "android", "mobile", "windows phone", "blackberry")


def is_mobile(request: Request) -> bool:
    """Phones get the phone view, everything else the desktop kiosk. Android tablets without 'Mobile' count as desktop."""
    ua = request.headers.get("user-agent", "").lower()
    if "ipad" in ua or ("android" in ua and "mobile" not in ua):
        return False
    return any(m in ua for m in MOBILE_MARKERS)


PRIVATE_CONFIG = ("access_code_hash", "github_token", "trusted_proxies", "bolero_admin_password", "hub_key", "hub_pin")


def base_context(request: Request) -> dict:
    """Context every page needs: event, tech session, sites, flash messages."""
    with get_db() as db:
        event = db.execute("SELECT * FROM event WHERE id = 1").fetchone()
        sites = db.execute("SELECT * FROM sites WHERE active = 1 ORDER BY sort_order, name").fetchall()
        tech = None
        sess = live_tech(db, request)
        if sess:
            t = db.execute("SELECT * FROM techs WHERE id = ?", (sess["tech_id"],)).fetchone()
            s = db.execute("SELECT * FROM sites WHERE id = ?", (sess["site_id"],)).fetchone()
            if t and s:
                tech = {"id": t["id"], "username": t["username"], "display_name": t["display_name"], "role": t["role"],
                        "site_id": s["id"], "site_name": s["name"]}
    hub_event = getattr(request.state, "hub_event", None) if is_hub() else None
    return {
        "request": request,
        "hub_mode": is_hub(),
        "hub_event": hub_event,
        "hub_link": _hub_link() if not is_hub() else None,
        "event": dict(event) if event else {},
        "sites": [{k: s[k] for k in s.keys() if k != "rtsp_url"} for s in sites],
        "tech": tech,
        "is_admin": is_admin(request),
        "msg": request.query_params.get("msg"),
        "err": request.query_params.get("err"),
        "config": {k: v for k, v in load_config().items() if k not in PRIVATE_CONFIG},
        "banner": banner_url(),
    }


def banner_url() -> str | None:
    """The banner photo an admin uploaded in Settings, shown in the page headers and on the idle mirror."""
    for p in UPLOAD_DIR.glob("banner.*"):
        return f"/uploads/{p.name}?v={int(p.stat().st_mtime)}"
    return None


def _hub_link() -> dict | None:
    """A site node linked to a hub: its connection state, for the admin header."""
    from .services import node
    return node.badge()


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    full = base_context(request)
    full.update(ctx)
    return templates.TemplateResponse(request, name, full)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    if is_hub():
        from .services import hub
        hub.start()
        yield
        hub.stop()
        return
    from .services import snapshots
    ok, detail = snapshots.integrity_check()
    if not ok:
        print(f"!! Database integrity check failed: {detail}. Restore a snapshot from data/backups via Admin > Backup.", flush=True)
    snapshots.start()
    from .services import bolero
    bolero.start()
    from .services import node
    node.start()
    yield
    node.stop()
    from .services.streams import stop_all
    stop_all()
    bolero.stop()
    snapshots.stop()


def create_app() -> FastAPI:
    ensure_dirs()
    if is_hub():
        from .services import hub
        hub.setup()
    else:
        init_db()
    app = FastAPI(title="RDR", version=__version__, docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
    app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
    from .services.streams import STREAM_DIR
    STREAM_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/streams", StaticFiles(directory=str(STREAM_DIR)), name="streams")

    from .routers import access, admin, api, hub, kiosk  # noqa: WPS433 (local import keeps startup order simple)

    @app.get("/uploads/{name}")
    def uploads(name: str):
        """The event logo. On the hub each event keeps its own, next to its database."""
        from fastapi import HTTPException
        from fastapi.responses import FileResponse
        from .db import current_db_path
        folder = UPLOAD_DIR if not is_hub() or name.startswith("banner.") else current_db_path().parent / "uploads"   # one banner photo for the whole machine
        p = (folder / name).resolve()
        if p.parent != folder.resolve() or not p.is_file():
            raise HTTPException(404, "Not found")
        return FileResponse(p)

    app.include_router(access.router)
    app.include_router(hub.router)
    app.include_router(kiosk.router)
    app.include_router(api.router)
    app.include_router(admin.router)

    def _still_admin(request: Request) -> bool:
        try:
            return is_admin(request)
        except sqlite3.OperationalError:   # on the ROC: the open event was deleted by this very request
            return False

    @app.middleware("http")
    async def refresh_admin_cookie(request: Request, call_next):
        """Admin sessions are idle-limited; every admin page visit extends them.
        Static files are revalidated on every load so an update never leaves a kiosk on old CSS/JS."""
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif not request.url.path.startswith(("/uploads/", "/streams/")):
            response.headers.setdefault("Cache-Control", "no-store")
        from .security import _admin_path   # /admin, and on a hub its admin pages under /hub
        if (_admin_path(request.url.path) and request.url.path not in ("/admin/logout", "/admin/settings/password")
                and "set-cookie" not in response.headers and _still_admin(request)):
            from .auth import ADMIN_COOKIE, admin_sid, admin_token, set_cookie
            set_cookie(response, request, ADMIN_COOKIE, admin_token(sid=admin_sid(request)), 60 * 60 * 12)
        return response

    # on the hub: which event's database this request works on (inside the security checks)
    from .hubmode import HubMiddleware
    app.add_middleware(HubMiddleware)
    # outermost, so it runs before everything above (see security.py)
    from .security import SecurityMiddleware
    app.add_middleware(SecurityMiddleware)

    @app.exception_handler(404)
    async def not_found(request: Request, exc):  # pragma: no cover - simple UX nicety
        # scripts (the API, and the admin pages' JSON saves) get JSON with the reason; a browser gets a page
        if request.url.path.startswith("/api/") or "json" in request.headers.get("content-type", ""):
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": "Not found", "detail": getattr(exc, "detail", None) or "Not found"}, status_code=404)
        page = render(request, "error.html", title="Not found", detail=str(request.url.path))
        page.status_code = 404
        return page

    import sqlite3

    @app.exception_handler(ValueError)
    async def bad_value(request: Request, exc):
        # a hand-typed or stale link (?type_id=x): a plain "bad request", not a server error
        if request.url.path.startswith("/api/") or "json" in request.headers.get("content-type", ""):
            from fastapi.responses import JSONResponse
            return JSONResponse({"error": "Bad request", "detail": "A value in that request is not usable."}, status_code=400)
        page = render(request, "error.html", title="Bad request", detail="A value in that link or form is not usable. Go back and try again.")
        page.status_code = 400
        return page

    @app.exception_handler(sqlite3.IntegrityError)
    async def integrity(request: Request, exc):
        # two desks creating the same SI or ID at once: the database refuses the second; say so, not a 500
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": "Conflict", "detail": "That already exists or refers to something that no longer exists. Reload and try again."}, status_code=409)

    return app


app = create_app()
