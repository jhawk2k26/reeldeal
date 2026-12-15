"""Phone access through `tailscale serve`: this PC's own tailnet name gets in, nothing else new does."""

import socket
import threading
import time

import httpx
import pytest
import uvicorn

from reeldeal.web import server


@pytest.fixture()
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "tailnet_name", lambda: "mypc.tail123.ts.net")
    data = tmp_path / "data"
    data.mkdir()
    app = server.create_app(data)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    end = time.time() + 15
    while not srv.started and time.time() < end:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    t.join(15)


def test_tailnet_host_allowed_only_for_this_pc(live):
    def get(host, path="/api/status", **kw):
        return httpx.request(kw.pop("method", "GET"), live + path, headers={"Host": host, **kw.pop("headers", {})}, **kw)
    assert get("mypc.tail123.ts.net").status_code == 200           # what tailscale serve forwards
    assert get("MYPC.tail123.ts.net:443").status_code == 200
    assert get("other.tail123.ts.net").status_code == 403            # another tailnet machine's name
    assert get("mypc.tail123.ts.net.evil.com").status_code == 403  # rebinding tricks
    assert get("evil.com").status_code == 403
    # the change guard still works through the proxy
    assert get("mypc.tail123.ts.net", "/api/jobs/1/cancel", method="POST").status_code == 403
    assert get("mypc.tail123.ts.net", "/api/jobs/1/cancel", method="POST", headers={"X-ReelDeal": "1"}).status_code == 404


def test_tailnet_through_the_real_proxy(live):
    """tailscale serve adds X-Forwarded-For with the phone's tailnet address; uvicorn reports that as the client."""
    def get(host, xff):
        return httpx.get(live + "/api/status", headers={"Host": host, "X-Forwarded-For": xff})
    assert get("mypc.tail123.ts.net", "100.101.102.103").status_code == 200
    assert get("mypc.tail123.ts.net", "fd7a:115c:a1e0::1234").status_code == 200
    assert get("mypc.tail123.ts.net", "203.0.113.9").status_code == 403  # not a tailnet address
    assert get("evil.com", "100.101.102.103").status_code == 403


def test_tailnet_name_learned_after_late_start(tmp_path, monkeypatch):
    """Started before Tailscale was up: the name is asked again (throttled) instead of locking the phone out."""
    names = iter([None, "mypc.tail123.ts.net"])
    monkeypatch.setattr(server, "tailnet_name", lambda: next(names, "mypc.tail123.ts.net"))
    clock = [1000.0]
    monkeypatch.setattr(server, "_clock", lambda: clock[0])
    data = tmp_path / "data"
    data.mkdir()
    from fastapi.testclient import TestClient
    c = TestClient(server.create_app(data), client=("100.101.102.103", 5000))
    h = {"Host": "mypc.tail123.ts.net"}
    assert c.get("/api/status", headers=h).status_code == 403   # too soon to ask again
    clock[0] += 31
    assert c.get("/api/status", headers={"Host": "other.tail123.ts.net"}).status_code == 403  # asks, learns mypc
    assert c.get("/api/status", headers=h).status_code == 200
