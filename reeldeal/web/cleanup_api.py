"""0.4 clean-up API: delete originals from quarantine, and spare copies of duplicated movies.

GET  /api/cleanup/quarantine          -> {items:[...], total}
POST /api/cleanup/quarantine/delete   {paths:[...], confirm:"DELETE"} -> {deleted, freed, refused:[{path, why}]}
GET  /api/cleanup/duplicates          -> {groups:[{title, year, size, files:[...]}]}
POST /api/cleanup/duplicates/delete   {file_id, confirm:"DELETE"} -> {quarantined, freed:0, kept}
POST /api/cleanup/duplicates/restore  {path} -> {restored}
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import HTTPException

from .. import cleanup, plex
from ..jobs import JobError


def register(app, settings, conn, runner) -> None:
    """server.create_app calls this once (conn = its per-request DB context manager)."""

    def call(fn, *args):
        try:
            with conn() as c:
                return fn(c, *args)
        except JobError as e:
            raise HTTPException(e.status, str(e)) from None

    @app.get("/api/cleanup/quarantine")
    def get_quarantine():
        return call(cleanup.list_quarantine, settings)

    @app.post("/api/cleanup/quarantine/delete")
    def delete_quarantine(body: dict):
        body = body or {}
        return call(cleanup.delete_quarantined, settings, body.get("paths"), body.get("confirm"))

    @app.post("/api/cleanup/duplicates/restore")
    def restore(body: dict):
        result = call(cleanup.restore_duplicate, settings, body.get("path"))
        try:
            runner.rescan(result["restored"])
        except Exception:
            result["warning"] = "Restored. Rescan to refresh the library."
        return result

    @app.get("/api/cleanup/duplicates")
    def get_duplicates():
        return call(cleanup.list_duplicates)

    @app.post("/api/cleanup/duplicates/delete")
    def delete_duplicate(body: dict):
        body = body or {}
        result, f = call(cleanup.delete_duplicate, body.get("file_id"), body.get("confirm"), settings)
        if (settings.data.get("plex") or {}).get("token"):  # let Plex notice it's gone; best effort
            folders = [str(Path(f["display_path"]).parent), str(Path(f["path"]).parent)]
            try:
                threading.Thread(target=plex.refresh, args=(settings.data, folders), name="plex-refresh-cleanup",
                                 daemon=True).start()
            except Exception:  # noqa: BLE001 - never fail the delete over Plex
                pass
        return result
