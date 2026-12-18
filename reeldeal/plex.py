"""Tell Plex to look at one folder again after a swap (Phase 2.10, optional).

Without a token this does nothing: Plex notices changed files on its own, just later. The token lives
only in settings.json (your own user folder). It is sent in a header, never in a URL, and never
appears in a log, an error message or an API response.

Plex's partial scan: GET /library/sections/{key}/refresh?path=<folder>. The folder has to be written
the way Plex knows the library (its own "Location"), so a P:\\ drive here may be \\\\nas\\share there:
we try every spelling of the folder we know against every library location.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "http://127.0.0.1:32400"
TIMEOUT = 10


def _norm(p: str) -> str:
    return p.replace("/", "\\").rstrip("\\").lower()


def _request(url: str, token: str, method: str = "GET"):
    req = urllib.request.Request(url, method=method, headers={"Accept": "application/json"})
    req.add_unredirected_header("X-Plex-Token", token)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 - a local URL from settings
        body = r.read()
    return json.loads(body) if body.strip().startswith(b"{") else None


def _why(e: Exception) -> str:
    """Plain English, and never the URL (it could carry the token in someone's hand-edited setting)."""
    if isinstance(e, urllib.error.HTTPError):
        return "Plex refused the token (401). Copy it again." if e.code == 401 else f"Plex answered {e.code}."
    if isinstance(e, urllib.error.URLError):
        return "Plex isn't answering at that address. Is Plex Media Server running?"
    return "Couldn't talk to Plex."


def playback(cfg: dict) -> str:
    """Only a confirmed idle server releases the playback hold."""
    try:
        base = (cfg.get("url") or DEFAULT_URL).rstrip("/")
        container = _request(f"{base}/status/sessions", cfg["token"])["MediaContainer"]
        items = container.get("Metadata", [])
        if not isinstance(items, list) or container.get("size", len(items) if items else None) != len(items):
            return "unavailable"
        for item in items:
            state = item["Player"]["state"]
            if state in ("playing", "buffering"):
                return "playing"
            if state not in ("paused", "stopped"):
                return "unavailable"
        return "idle"
    except Exception:
        return "unavailable"


def sections(base: str, token: str) -> list[dict]:
    """[{key, title, locations}] for every library."""
    data = _request(f"{base.rstrip('/')}/library/sections", token) or {}
    out = []
    for d in (data.get("MediaContainer") or {}).get("Directory") or []:
        out.append({"key": str(d.get("key")), "title": d.get("title"),
                    "locations": [loc.get("path") for loc in d.get("Location") or [] if loc.get("path")]})
    return out


def match(libs: list[dict], folders: list[str]) -> tuple[dict, str] | None:
    """The library holding one of these folders, and that folder spelled the way Plex knows it."""
    best = None
    for f in folders:
        nf = _norm(f)
        for lib in libs:
            for loc in lib["locations"]:
                nl = _norm(loc)
                if nf == nl or nf.startswith(nl + "\\"):
                    rest = f.replace("/", "\\").rstrip("\\")[len(nl):]
                    sep = "/" if "/" in loc and "\\" not in loc else "\\"
                    path = loc.rstrip("/\\") + rest.replace("\\", sep)
                    if best is None or len(nl) > best[2]:  # the most specific location wins
                        best = (lib, path, len(nl))
    return (best[0], best[1]) if best else None


def refresh(settings: dict, folders: list[str]) -> dict:
    """Ask Plex to rescan one folder. Never raises: a failed refresh only means Plex finds it later."""
    cfg = settings.get("plex") or {}
    token, base = (cfg.get("token") or "").strip(), (cfg.get("url") or DEFAULT_URL).rstrip("/")
    if not token:
        return {"ok": False, "skipped": True, "why": "No Plex token set."}
    try:
        hit = match(sections(base, token), [f for f in folders if f])
        if not hit:
            return {"ok": False, "why": "None of your Plex libraries contains that folder."}
        lib, path = hit
        url = f"{base}/library/sections/{lib['key']}/refresh?{urllib.parse.urlencode({'path': path})}"
        try:
            _request(url, token)
        except urllib.error.HTTPError as e:
            if e.code not in (404, 405):
                raise
            _request(url, token, method="PUT")  # some Plex versions want PUT here
        return {"ok": True, "library": lib["title"], "path": path}
    except Exception as e:  # noqa: BLE001 - see docstring
        return {"ok": False, "why": _why(e)}


def check(settings: dict) -> dict:
    """For the Settings page: does the token work, and which libraries can we see?"""
    cfg = settings.get("plex") or {}
    token, base = (cfg.get("token") or "").strip(), (cfg.get("url") or DEFAULT_URL).rstrip("/")
    if not token:
        return {"ok": False, "why": "No Plex token set."}
    try:
        libs = sections(base, token)
        return {"ok": True, "libraries": [{"title": x["title"], "locations": x["locations"]} for x in libs]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": _why(e)}
