"""In a real browser: drone clips in the library, the shrink options panel whose numbers follow the
settings, and the Retry button on a failed job. Needs Playwright + Chromium, like test_ui.py."""

import re
import socket
import threading
import time

import pytest

pw = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from reeldeal import db, footage  # noqa: E402
from reeldeal.probe import normalize  # noqa: E402
from reeldeal.scanner import make_row  # noqa: E402
from reeldeal.web.server import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def live(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    app = create_app(data)
    conn = db.connect(data / "library.db")
    path = r"X:\Drone\2019\DJI_0636.MP4"
    raw = {"format": {"format_name": "mov,mp4", "duration": "60", "bit_rate": "100000000",
                      "tags": {"creation_time": "2019-07-06T08:15:00.000000Z", "location": "+33.99-081.03/"}},
           "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264", "width": 3840, "height": 2160, "pix_fmt": "yuv420p",
                        "r_frame_rate": "30/1", "avg_frame_rate": "30/1", "bit_rate": "100000000", "tags": {"handler_name": "DJI.AVC"}}]}
    size = 750_000_000
    media = normalize(raw, size=size)
    name = footage.parse_name(path)
    analysis = footage.analyze(media, name, raw)
    assert analysis["estimate"]["verdict"] == "shrink"
    db.upsert(conn, {"root": "X:\\Drone", "path": path, "display_path": path, "size": size, "mtime": 1.0, "status": "ok",
                     "probe_version": 1, "analysis_version": 1, "name": name, "media": media, "analysis": analysis,
                     "row": make_row(path, size, media, name, analysis, "ok"), "raw": raw, "scanned_at": time.time()})
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    jid = db.job_create(conn, fid, "shrink", {"preset": "excellent"})
    db.job_update(conn, jid, state="failed", error="ffmpeg failed (exit code 1): test", started=time.time() - 60, finished=time.time())
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    end = time.time() + 15
    while not server.started and time.time() < end:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", fid
    server.should_exit = True
    t.join(15)


def _bytes(text: str) -> float:
    m = re.search(r"about ([\d.]+) (MB|GB)", text)
    assert m, text
    return float(m.group(1)) * (1024 if m.group(2) == "GB" else 1)


def test_drone_clip_live_estimate_and_retry(live):
    base, fid = live
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        # 404s from endpoints that arrive with the encoder/resume updates are expected until those merge
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)
        page.on("pageerror", lambda e: errors.append(str(e)))

        page.goto(f"{base}/#/library")
        page.get_by_role("button", name="Drone").click()
        page.get_by_text("DJI_0636").first.click()
        out = page.locator(f"#estout-{fid}")
        page.wait_for_function(f"() => /After shrinking/.test(document.querySelector('#estout-{fid}')?.textContent || '')", timeout=15000)
        before = _bytes(out.text_content())
        assert page.get_by_text("Drone footage").first.is_visible()

        page.select_option("select[data-enc=preset]", "compact")  # the numbers must follow the setting, no Shrink click needed
        page.wait_for_function(f"() => !document.querySelector('#estout-{fid}').classList.contains('stale')", timeout=15000)
        page.wait_for_timeout(300)
        after = _bytes(out.text_content())
        assert after < before, (before, after)
        assert page.evaluate("JSON.parse(localStorage.getItem('reeldeal.enc')).preset") == "compact"  # remembered

        page.goto(f"{base}/#/queue")
        page.get_by_role("button", name="Retry").click()
        page.locator("#toast").filter(has_text=re.compile("Queued again|Resuming|Retry arrives")).wait_for(timeout=10000)
        browser.close()
    assert errors == []


def test_estimate_warnings_show_in_the_drawer(live):
    """B's estimate warnings (DV drop, AV1 players, approximate VMAF...) must reach the user before they press Shrink."""
    import json
    base, fid = live
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()

        def add_warning(route):
            resp = route.fetch()
            body = resp.json()
            for it in body.get("items") or []:
                it["warnings"] = ["Dolby Vision would be dropped", {"text": "HDR: VMAF is approximate."}]
            route.fulfill(response=resp, body=json.dumps(body))
        page.route("**/api/estimate", add_warning)
        page.goto(f"{base}/#/library")
        page.get_by_role("button", name="Drone").click()
        page.get_by_text("DJI_0636").first.click()
        box = page.locator(f"#estout-{fid} .estwarn")
        box.wait_for(timeout=15000)
        text = box.text_content()
        assert "Dolby Vision would be dropped" in text and "VMAF is approximate" in text
        browser.close()


def test_setup_and_cpu_fallback(live):
    base, fid = live
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.route("**/api/dashboard", lambda r: r.fulfill(json={"files": 0, "sources": []}))
        page.route("**/api/encoders", lambda r: r.fulfill(json={"available": {"libx265": True, "hevc_nvenc": False}}))
        page.add_init_script("""localStorage.setItem('reeldeal.enc', JSON.stringify({hardware:'gpu'}))""")
        page.goto(base)
        page.get_by_text("Pick drives", exact=True).wait_for()
        page.get_by_text("Set up TVs and optional Plex").click()
        page.get_by_text("libx265", exact=True).wait_for()
        page.goto(f"{base}/#/library")
        page.get_by_role("button", name="Drone").click()
        page.get_by_text("DJI_0636").first.click()
        assert page.locator("select[data-enc=hardware]").input_value() == "cpu"
        browser.close()


def test_queue_controls_live(live):
    base, _ = live
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{base}/#/queue")
        page.get_by_text("Pause queue", exact=True).click(timeout=8000)
        page.get_by_text("Resume queue", exact=True).wait_for(timeout=5000)
        page.get_by_text("Schedule & limits", exact=True).first.click()
        page.locator("#hours").check()
        page.locator("#qmax").fill("1")
        page.locator('[data-modal="yes"]').click()
        page.get_by_text("22:00 to 06:00", exact=False).first.wait_for(timeout=5000)
        page.reload()
        page.get_by_text("Resume queue", exact=True).click(timeout=5000)
        page.get_by_text("Pause queue", exact=True).wait_for(timeout=5000)
        browser.close()


def test_automation_live(live):
    base, _ = live
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.route("**/api/encoders", lambda r: r.fulfill(json={"available": {"libx265": True}}))
        page.add_init_script("""
          window.EventSource = class { constructor() { window.feed = this; } };
          window.sent = [];
          window.Notification = class {
            static permission = "granted";
            static async requestPermission() { return "granted"; }
            constructor(title, opts) { sent.push(opts.body); }
          };
          window.tick = alerts => feed.onmessage({data: JSON.stringify({alerts, running:false})});
        """)
        page.goto(base + "/#/settings")
        page.locator('[data-auto="watch"]').check(timeout=10000)
        page.get_by_text("Automation saved.", exact=True).wait_for()
        page.reload()
        page.locator("#alerts").wait_for()
        assert page.locator('[data-auto="watch"]').is_checked()
        assert page.locator('[data-auto="pause"]').is_disabled()
        page.locator("#alerts").select_option("desktop")
        events = [dict(id=1, state="done", finished=1, action="shrink")]
        page.evaluate("tick", events)
        events.extend([dict(id=2, state="failed", finished=2, action="shrink"),
                       dict(id=2, state="done", finished=3, action="shrink")])
        page.evaluate("tick", events)
        page.evaluate("tick", events)
        page.wait_for_function("sent.length === 2", timeout=5000)
        assert "failed" in page.evaluate("sent[0]") and "finished" in page.evaluate("sent[1]")
        page.locator("#alerts").select_option("off")
        events.append(dict(id=3, state="done", finished=4, action="shrink"))
        page.evaluate("tick", events)
        page.locator("#alerts").select_option("desktop")
        page.evaluate("tick", events)
        page.evaluate("navigator.locks.request('reeldeal.alert', () => {})")
        assert len(page.evaluate("sent")) == 2
        browser.close()
