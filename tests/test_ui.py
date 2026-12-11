"""2.9 acceptance in a real browser: queue a job, watch its progress arrive over SSE, cancel it.

Needs Playwright + its Chromium (pip install playwright; python -m playwright install chromium).
The job is fake (ffmpeg reading a test pattern in real time), so no video is touched.
"""

import shutil
import socket
import threading
import time

import pytest

pw = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from reeldeal import db  # noqa: E402
from reeldeal.jobs import Plan  # noqa: E402
from reeldeal.web.server import create_app  # noqa: E402

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    app = create_app(data)
    runner = app.state.jobs
    runner.preflight = lambda *a, **k: {}
    # 60 s of test pattern at real speed: plenty of time to see progress move and to cancel
    runner.builders["free-fix"] = lambda ctx: Plan(
        cmd=[FFMPEG, "-hide_banner", "-nostdin", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=24:duration=60",
             "-f", "null", "-"], duration=60)
    conn = db.connect(data / "library.db")
    path = r"X:\Movies\Heat (1995)\Heat (1995).mkv"
    db.upsert(conn, {"root": "X:\\", "path": path, "display_path": path, "size": 10**9, "mtime": 1.0, "status": "ok",
                     "probe_version": 1, "analysis_version": 1, "name": {"title": "Heat", "year": 1995},
                     "media": {"duration": 60.0},
                     "row": {"path": path, "size": 10**9, "status": "ok", "title": "Heat", "year": 1995, "attention": ["free-fix"]},
                     "scanned_at": time.time()})
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    end = time.time() + 15
    while not server.started and time.time() < end:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", fid, runner
    server.should_exit = True
    t.join(15)


def test_queue_progress_and_cancel(live):
    base, fid, runner = live
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"{base}/#/queue")
        page.get_by_text("Nothing running").wait_for()

        # queue it the way the dashboard's "Fix all" does
        page.goto(f"{base}/#/")
        page.get_by_role("button", name="Fix all 1").click()
        page.get_by_role("button", name="Queue 1").click()
        page.get_by_role("button", name="Working").wait_for(timeout=10000)  # the top-bar pill

        page.goto(f"{base}/#/queue")
        meta = page.locator(".joblist .job .meta").first
        page.wait_for_function("() => /([1-9]\\d*)%/.test(document.querySelector('.joblist .job .meta')?.textContent || '')",
                               timeout=20000)
        first = int(meta.text_content().split("%")[0])
        page.wait_for_function(f"() => parseInt(document.querySelector('.joblist .job .meta').textContent) > {first}",
                               timeout=20000)  # it moves without a reload: SSE
        assert "realtime" in meta.text_content()

        page.get_by_role("button", name="Cancel").click()
        page.get_by_text("Nothing running").wait_for(timeout=15000)
        assert page.locator(".joblist .job").filter(has_text="Cancelled").count() == 1
        assert page.locator("#jobpill").is_hidden()
        browser.close()
    assert runner.get(1)["state"] == "cancelled"
    assert errors == []
