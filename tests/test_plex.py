"""2.10: the optional Plex partial scan, against a tiny fake Plex."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from reeldeal import plex
from reeldeal.web.server import create_app

TOKEN = "abcDEF123-fake"
LIBS = {"MediaContainer": {"Directory": [
    {"key": "1", "title": "Movies", "Location": [{"path": "\\\\nas\\Media"}]},
    {"key": "2", "title": "Kids", "Location": [{"path": "\\\\nas\\Media\\Kids"}]},
    {"key": "3", "title": "TV", "Location": [{"path": "/mnt/tv"}]},
]}}


@pytest.fixture()
def fake_plex():
    calls = []

    class H(BaseHTTPRequestHandler):
        def _go(self):
            u = urlparse(self.path)
            calls.append({"method": self.command, "path": u.path, "query": parse_qs(u.query),
                          "token": self.headers.get("X-Plex-Token"), "raw": self.path})
            if self.headers.get("X-Plex-Token") != TOKEN:
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps(LIBS).encode() if u.path == "/library/sections" else b""
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_PUT = _go

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", calls
    srv.shutdown()


def test_match_picks_the_most_specific_library():
    libs = [{"key": d["key"], "title": d["title"], "locations": [x["path"] for x in d["Location"]]}
            for d in LIBS["MediaContainer"]["Directory"]]
    lib, path = plex.match(libs, ["P:\\Cars 2 (2011)", "\\\\nas\\Media\\Cars 2 (2011)"])
    assert lib["key"] == "1" and path == "\\\\nas\\Media\\Cars 2 (2011)"
    lib, path = plex.match(libs, ["\\\\nas\\MEDIA\\Kids\\Up (2009)"])
    assert lib["key"] == "2" and path == "\\\\nas\\Media\\Kids\\Up (2009)"
    assert plex.match(libs, ["\\\\nas\\Mediax\\Up"]) is None  # a prefix of the name isn't the folder
    assert plex.match(libs, ["/mnt/tv/Show/Season 01"])[1] == "/mnt/tv/Show/Season 01"


def test_refresh(fake_plex):
    url, calls = fake_plex
    s = {"plex": {"url": url, "token": TOKEN}}
    r = plex.refresh(s, ["P:\\Heat (1995)", "\\\\nas\\Media\\Heat (1995)"])
    assert r == {"ok": True, "library": "Movies", "path": "\\\\nas\\Media\\Heat (1995)"}
    ref = calls[-1]
    assert ref["path"] == "/library/sections/1/refresh" and ref["query"]["path"] == ["\\\\nas\\Media\\Heat (1995)"]
    assert all(c["token"] == TOKEN and TOKEN not in c["raw"] for c in calls)  # header only, never in a URL

    assert plex.refresh({"plex": {"url": url, "token": ""}}, ["X:\\a"])["skipped"]
    bad = plex.refresh({"plex": {"url": url, "token": "wrong"}}, ["X:\\a"])
    assert not bad["ok"] and "401" in bad["why"] and "wrong" not in bad["why"]
    assert "isn't answering" in plex.refresh({"plex": {"url": "http://127.0.0.1:1", "token": TOKEN}}, ["X:\\a"])["why"]
    assert "None of your Plex libraries" in plex.refresh(s, ["Z:\\Elsewhere"])["why"]


def test_plex_api_never_returns_the_token(tmp_path, fake_plex):
    url, _ = fake_plex
    data = tmp_path / "data"
    data.mkdir()
    with TestClient(create_app(data), base_url="http://127.0.0.1:8795") as c:
        h = {"X-ReelDeal": "1"}
        assert c.get("/api/plex").json()["has_token"] is False
        assert c.put("/api/plex", json={"token": TOKEN}).status_code == 403
        assert c.put("/api/plex", json={"token": "has space"}, headers=h).status_code == 400
        assert c.put("/api/plex", json={"url": "ftp://x"}, headers=h).status_code == 400
        r = c.put("/api/plex", json={"token": TOKEN, "url": url}, headers=h).json()
        assert r == {"url": url, "has_token": True}
        for path in ("/api/plex", "/api/settings", "/api/status"):
            assert TOKEN not in c.get(path).text
        chk = c.post("/api/plex/check", headers=h).json()
        assert chk["ok"] and [x["title"] for x in chk["libraries"]] == ["Movies", "Kids", "TV"]
        assert c.put("/api/plex", json={"token": ""}, headers=h).json()["has_token"] is False
