"""Drone/camera footage sources (DJI mode): judged on size only, cut-off clips flagged, dates kept."""

import json
import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from reeldeal import footage
from reeldeal.probe import normalize
from reeldeal.web.server import create_app

H = {"X-ReelDeal": "1"}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


def _raw(codec="h264", w=3840, h=2160, fps="30/1", vbr=100_000_000, dur=60.0, tags=None, handler="DJI.AVC"):
    return {"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": str(dur), "bit_rate": str(vbr + 0),
                       "tags": tags or {"creation_time": "2019-07-06T08:15:00.000000Z", "location": "+33.99-081.03+1.7/"}},
            "streams": [{"index": 0, "codec_type": "video", "codec_name": codec, "width": w, "height": h, "pix_fmt": "yuv420p",
                         "r_frame_rate": fps, "avg_frame_rate": fps, "bit_rate": str(vbr), "color_transfer": "bt709",
                         "tags": {"handler_name": handler}}]}


def test_parse_name_and_origin():
    n = footage.parse_name("O:\\Drone\\Videos\\2019\\2019-07\\DJI_0636.MP4")
    assert n["kind"] == "footage" and n["title"] == "DJI_0636" and n["year"] == 2019 and n["file"] == "DJI_0636.MP4"
    assert footage.parse_name("O:\\x\\DJI_20250512143022_0001_D.MP4")["year"] == 2025
    assert footage.origin("DJI_0636.MP4", _raw())["kind"] == "camera"
    assert footage.origin("DJI_0636.MP4", _raw())["has_gps"] is True
    assert footage.origin("dji_export_20221112_235311_1668315191387_editor.mp4", _raw())["kind"] == "app-export"
    assert footage.origin("DJI_0886.MP4", _raw(tags={"encoder": "Lavf56.15.102"}, handler="VideoHandler"))["kind"] == "reencoded"


def test_4k_h264_drone_clip_is_worth_shrinking():
    raw = _raw()
    media = normalize(raw, size=int(100e6 / 8 * 60))
    a = footage.analyze(media, footage.parse_name("O:\\D\\DJI_0001.MP4"), raw)
    est = a["estimate"]
    assert est["verdict"] == "shrink" and "shrinkable" in a["attention"]
    assert a["playback"] == [] and a["footage"]["kind"] == "camera"
    # 4K30 H.264 at 100 Mbps -> roughly 25-35 Mbps HEVC: 60-80% smaller, never a fantasy 95%
    assert 0.6 <= est["savings"] / media["size"] <= 0.8, est


def test_lean_1080p_clip_is_left_alone():
    raw = _raw(w=1920, h=1080, vbr=8_000_000)
    media = normalize(raw, size=int(8e6 / 8 * 60))
    est = footage.analyze(media, footage.parse_name("O:\\D\\DJI_0002.MP4"), raw)["estimate"]
    assert est["verdict"] == "leave"


def test_header_underreporting_uses_overall_bitrate():
    raw = _raw(w=1920, h=1080, vbr=15_000_000)
    raw["format"]["bit_rate"] = "60000000"
    media = normalize(raw, size=int(60e6 / 8 * 60))
    est = footage.estimate(media)
    assert est["src_video_mbps"] >= 55


def test_cut_off_recording_is_flagged_not_called_replaceable():
    raw = {"error": {"code": -1094995529, "string": "Invalid data found when processing input"}}
    media = normalize(raw, size=50_000_000)
    a = footage.analyze(media, footage.parse_name("O:\\D\\DJI_0003.MP4"), raw, "[mov,mp4] moov atom not found")
    assert a["attention"] == ["truncated"] and a["estimate"]["verdict"] == "broken"
    assert "untrunc" in a["estimate"]["reason"]


def test_restore_times(tmp_path):
    orig, new = tmp_path / "q.mp4", tmp_path / "n.mp4"
    orig.write_bytes(b"a")
    new.write_bytes(b"b")
    old = time.time() - 5 * 365 * 86400
    os.utime(orig, (old, old))
    res = footage.restore_times(str(new), str(orig))
    assert abs(os.stat(new).st_mtime - old) < 2 and abs(res["mtime"] - old) < 2


def test_source_for_longest_match():
    srcs = [{"path": "\\\\nas\\organized\\", "display": "O:\\"}, {"path": "\\\\nas\\organized\\Drone", "display": "O:\\Drone", "role": "footage"}]
    assert footage.source_for("\\\\nas\\organized\\Drone\\a.mp4", srcs)["role"] == "footage"
    assert footage.source_for("O:\\Drone\\x\\a.mp4", srcs, key="display")["role"] == "footage"
    assert footage.role_of(footage.source_for("\\\\nas\\organized\\Movies\\a.mkv", srcs)) == "plex"


@needs_ffmpeg
def test_footage_source_end_to_end(tmp_path):
    lib = tmp_path / "Drone" / "2019"
    lib.mkdir(parents=True)
    clip = lib / "DJI_0001.MP4"
    subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "60M", "-metadata", "creation_time=2019-07-06T08:15:00Z",
                    str(clip)], check=True)
    (lib / "DJI_0002.MP4").write_bytes(b"\0" * 2_000_000)  # cut off before the index was written
    (lib / "DJI_0001.LRF").write_bytes(b"\0" * 2_000_000)  # DJI proxy: not a video ReelDeal scans
    (lib / "DJI_0001.SRT").write_text("1\n00:00:00,000 --> 00:00:01,000\nGPS\n")
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"scan": {"min_size_mb": 20}}), encoding="utf-8")
    with TestClient(create_app(data), base_url="http://127.0.0.1:8795") as c:
        assert c.post("/api/sources", json={"path": str(tmp_path / "Drone"), "role": "nope"}, headers=H).status_code == 400
        r = c.post("/api/sources", json={"path": str(tmp_path / "Drone"), "role": "footage"}, headers=H)
        assert r.status_code == 200 and r.json()["configured"][0]["role"] == "footage"
        assert c.post("/api/scan", json={}, headers=H).status_code == 200
        c.app.state.scanner.wait(60)
        rows = {os.path.basename(x["path"]): x for x in c.get("/api/library").json()["rows"]}
        assert set(rows) == {"DJI_0001.MP4", "DJI_0002.MP4"}  # small clips kept (footage floor is 1 MB), .LRF skipped
        assert rows["DJI_0001.MP4"]["kind"] == "footage" and rows["DJI_0001.MP4"]["playback"] == {}
        assert rows["DJI_0001.MP4"]["shot"] == "2019-07-06"
        assert rows["DJI_0002.MP4"]["attention"] == ["truncated"]
        dash = c.get("/api/dashboard").json()
        assert dash["footage"]["count"] == 2 and dash["footage"]["cut_off"] == 1 and dash["movies"] == 0
        # Flip it to a Plex folder: re-judged at once, no re-probe
        src = c.get("/api/sources").json()["configured"][0]["path"]
        r = c.patch("/api/sources", json={"path": src, "role": "plex"}, headers=H)
        assert r.status_code == 200 and r.json()["reanalyzed"] == 2
        rows = {os.path.basename(x["path"]): x for x in c.get("/api/library").json()["rows"]}
        assert rows["DJI_0001.MP4"]["kind"] != "footage"


def test_quote_passes_encoder_options(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    app = create_app(data)
    seen = {}
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        def fake_quote(file_id, action, params=None):
            seen.update(params or {})
            return {"ok": True}
        app.state.jobs.quote = fake_quote
        r = c.get("/api/jobs/quote", params={"file_id": 1, "action": "shrink", "preset": "good", "codec": "av1",
                                             "hardware": "cpu", "speed": "slow", "cap_1080p": "true", "audio": "main_dd",
                                             "subs": "strip", "profile": "footage", "junk": "x"})
        assert r.status_code == 200
    assert seen == {"preset": "good", "codec": "av1", "hardware": "cpu", "speed": "slow", "cap_1080p": True,
                    "audio": "main_dd", "subs": "strip", "profile": "footage"}
