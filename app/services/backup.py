"""Full backup and restore of everything RDR stores, as one zip.

The zip holds:
  rdr.db          consistent SQLite snapshot (database, settings, history)
  config.json     server config (port, update source; token optional)
  uploads/...     event logo
  manifest.json   version + timestamp

Restoring replaces the database and uploads, so the admin confirms first,
and the server restarts afterwards so every connection reopens the new file.
"""
from __future__ import annotations

import io
import json
import re
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..config import CONFIG_PATH, DATA_DIR, DB_PATH, UPLOAD_DIR, ensure_dirs, load_config, save_config

SENSITIVE_KEYS = ("github_token", "bolero_admin_password")   # in an export only when asked for
# How this machine is reached from outside belongs to the machine: never exported, never replaced by a restore
# This machine's link to a hub, its role and where it takes updates from also stay: a backup from elsewhere
# (or a doctored one) must not point Update at another repository or make this node act as another.
MACHINE_KEYS = ("access_code_hash", "remote_access", "access_scope", "trusted_proxies", "public_hosts", "local_hosts", "remote_admin",
                "hub_url", "hub_key", "hub_pin", "role", "github_repo")
# Restored uploads are flat logo files: a plain name, nothing that could climb out of the uploads folder.
_UPLOAD_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
MAX_UNPACKED = 2 * 1024 ** 3      # a zip bomb stops here, not when the disk is full
MAX_UPLOAD_FILE = 16 * 1024 ** 2


def create(include_token: bool = False) -> tuple[str, bytes]:
    """Return (filename, zip bytes)."""
    ensure_dirs()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # Consistent DB snapshot via the SQLite backup API (works while the app is live).
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "rdr.db"
            src = sqlite3.connect(DB_PATH)
            dst = sqlite3.connect(snap)
            with dst:
                src.backup(dst)
            src.close(); dst.close()
            zf.write(snap, "rdr.db")
        cfg = load_config()
        for k in MACHINE_KEYS + (() if include_token else SENSITIVE_KEYS):
            cfg.pop(k, None)
        zf.writestr("config.json", json.dumps(cfg, indent=2))
        if UPLOAD_DIR.exists():
            for f in UPLOAD_DIR.rglob("*"):
                if f.is_file():
                    zf.write(f, f"uploads/{f.relative_to(UPLOAD_DIR).as_posix()}")
        zf.writestr("manifest.json", json.dumps({"app": "RDR", "version": __version__, "created": datetime.now().isoformat(timespec="seconds")}))
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return f"rdr-backup-{stamp}.zip", buf.getvalue()


def _zip(src: bytes | Path) -> zipfile.ZipFile:
    """A backup given as bytes, or as a file on disk (an upload is kept on disk, not in memory)."""
    return zipfile.ZipFile(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src)


def _unpack_db(zf: zipfile.ZipFile, dest: Path) -> None:
    with zf.open("rdr.db") as fin, open(dest, "wb") as fout:
        shutil.copyfileobj(fin, fout, 1024 * 1024)   # streamed: the database can be large


def inspect(blob: bytes | Path) -> dict:
    """Validate an uploaded backup and describe it without applying it."""
    with _zip(blob) as zf:
        names = set(zf.namelist())
        if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED:
            raise ValueError("The backup unpacks to more than 2 GB: not an RDR backup")
        if "rdr.db" not in names:
            raise ValueError("Not an RDR backup: rdr.db is missing")
        manifest = json.loads(zf.read("manifest.json")) if "manifest.json" in names else {}
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rdr.db"
            _unpack_db(zf, p)
            con = sqlite3.connect(p)
            try:
                if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("The database inside the backup is corrupt")
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"devices", "people", "transactions"} <= tables:
                    raise ValueError("The database inside the backup is not an RDR database")
                ev = con.execute("SELECT name, show_name FROM event WHERE id = 1").fetchone()
                counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("people", "devices", "transactions", "sites", "techs")}
            finally:
                con.close()
        return {
            "version": manifest.get("version", "?"), "created": manifest.get("created", "?"),
            "event": ev[0] if ev else "", "show": ev[1] if ev else "", "counts": counts,
            "has_logo": any(n.startswith("uploads/") for n in names), "has_config": "config.json" in names,
        }


def restore(blob: bytes | Path, restore_config: bool = True) -> dict:
    """Replace the live data with the backup. Caller must restart the server afterwards."""
    info = inspect(blob)
    ensure_dirs()
    from .snapshots import snapshot
    snapshot("prerestore")
    with _zip(blob) as zf:
        tmp_db = DATA_DIR / "rdr.db.restore"
        _unpack_db(zf, tmp_db)
        # Drop WAL/SHM leftovers from the old database, then swap files.
        for suffix in ("-wal", "-shm"):
            p = Path(str(DB_PATH) + suffix)
            if p.exists():
                p.unlink()
        if DB_PATH.exists():
            shutil.copy2(DB_PATH, DATA_DIR / "rdr.db.before-restore")
        tmp_db.replace(DB_PATH)
        if UPLOAD_DIR.exists():
            shutil.rmtree(UPLOAD_DIR)
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        root = UPLOAD_DIR.resolve()
        for i in zf.infolist():
            name = i.filename[len("uploads/"):] if i.filename.startswith("uploads/") else None
            if not name or not _UPLOAD_NAME.match(name) or i.file_size > MAX_UPLOAD_FILE:
                continue   # anything else in the zip is not ours to write (zip slip, absolute paths, sub-folders)
            dest = (root / name).resolve()
            if dest.parent != root:
                continue
            dest.write_bytes(zf.read(i))
        if restore_config and "config.json" in zf.namelist():
            current = load_config()
            incoming = json.loads(zf.read("config.json"))
            if not isinstance(incoming, dict):
                raise ValueError("config.json in the backup is not usable")
            # Keep this machine's passwords if the backup has none, and always its remote access setup
            for k in SENSITIVE_KEYS:
                if k not in incoming and k in current:
                    incoming[k] = current[k]
            for k in MACHINE_KEYS:
                incoming.pop(k, None)
                if k in current:
                    incoming[k] = current[k]
            save_config(incoming)
    return info
