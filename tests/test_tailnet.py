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
