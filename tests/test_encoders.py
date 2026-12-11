"""0.3.0 encoders, presets, stream options, live estimates and the encode options API (no encoding here)."""

import json
import sqlite3
import threading
from pathlib import Path

import pytest

from reeldeal import db, encoders, streams
from reeldeal.analysis.estimate import estimate_for, schedule
from reeldeal.encoders import ENCODERS, Factors, Options, lane_for, next_q, options_for, video_args, video_filter
from reeldeal.jobs import JobError

UHD_HDR = {"width": 3840, "height": 2160, "resolution": "4K", "codec": "hevc", "fps": 23.976, "bitrate": 60e6,
           "hdr_base": "HDR10", "pix_fmt": "yuv420p10le", "bit_depth": 10}
HD_SDR = {"width": 1920, "height": 1080, "resolution": "1080p", "codec": "h264", "fps": 23.976, "bitrate": 20e6,
          "hdr_base": None, "pix_fmt": "yuv420p", "bit_depth": 8, "color_primaries": "bt709", "color_transfer": "bt709",
          "color_space": "bt709"}


def media(video, audio=None, subs=None, dur=7200.0, size=30 * 1024 ** 3):
    return {"ok": True, "video": video, "duration": dur, "size": size,
            "audio": audio if audio is not None else [{"codec": "truehd", "channels": 8, "default": True, "language": "eng", "bitrate": 4_000_000}],
            "subtitles": subs or []}


def file(m, path="P:\\x\\Movie.mkv", **kw):
    return {"id": 1, "path": path, "size": m.get("size"), "mtime": 1.0, "media": m, "analysis": {}, "row": {}, "name": {}, **kw}


# ---------------------------------------------------------------- options
def test_options_parse_and_encoder_choice():
    o = Options.parse(None)
    assert (o.codec, o.hardware, o.preset, o.speed, o.cap_1080p, o.audio, o.subs) == ("hevc", "gpu", "excellent", "balanced", False, "all", "keep")
    assert o.encoder().id == "hevc_nvenc"
    assert Options.parse({"codec": "AV1", "hardware": "cpu"}).encoder().id == "libsvtav1"
    assert Options.parse({"codec": "hevc", "hardware": "cpu"}).encoder().id == "libx265"
    h = Options.parse({"codec": "av1", "hardware": "hybrid", "cap_1080p": "true"})
    assert h.lanes() == ("gpu", "cpu") and h.cap_1080p
    assert h.encoder("cpu").id == "libsvtav1" and h.encoder("gpu").id == "av1_nvenc" and h.encoder(None).id == "av1_nvenc"
    with pytest.raises(JobError, match="Unknown preset"):
        Options.parse({"preset": "insane"})
    with pytest.raises(JobError, match="Unknown hardware"):
        Options.parse({"hardware": "tpu"})
    assert set(encoders.PRESETS) == {"archive", "excellent", "great", "good", "compact"}
    assert [encoders.PRESETS[p]["target"] for p in encoders.PRESET_ORDER] == [97, 95, 93, 90, 87]


def test_footage_sources_default_to_footage_profile():
    f = {"row": {"kind": "footage"}}
    assert options_for(f, {}).profile == "footage"
    assert options_for(f, {"profile": "plex"}).profile == "plex"  # an explicit choice wins
    assert options_for({"row": {"kind": "movie"}}, {}).profile == "plex"


def test_lane_for():
    assert lane_for({"action": "shrink", "params": {"hardware": "cpu"}}) == "cpu"
    assert lane_for({"action": "sample", "params": {}}) == "gpu"
    assert lane_for({"action": "shrink", "params": {"hardware": "hybrid"}}) == ("gpu", "cpu")
    assert lane_for({"action": "free-fix", "params": {}}) is None
    assert lane_for({"action": "shrink", "params": {"hardware": "nonsense"}}) == "gpu"  # bad params fail in the builder


# ---------------------------------------------------------------- ffmpeg args
def test_video_args_per_encoder():
    o = Options()
    nv = video_args(ENCODERS["hevc_nvenc"], 22, o, UHD_HDR, True)
    assert nv[:4] == ["-c:v", "hevc_nvenc", "-preset", "p7"] and nv[nv.index("-maxrate") + 1] == "250M"
    assert nv[nv.index("-cq") + 1] == "22" and "p010le" in nv and "smpte2084" in nv and "main10" in nv
    av = video_args(ENCODERS["av1_nvenc"], 30, o, UHD_HDR, True)
    assert "av1_nvenc" in av and "-profile:v" not in av and av[av.index("-cq") + 1] == "30"
    x = video_args(ENCODERS["libx265"], 20, o, UHD_HDR, True)
    assert x[x.index("-preset") + 1] == "medium" and "hdr10=1" in x[x.index("-x265-params") + 1]
    assert x[x.index("-crf") + 1] == "20" and "yuv420p10le" in x
    xs = video_args(ENCODERS["libx265"], 20, o, HD_SDR, False)
    assert "hdr10" not in xs[xs.index("-x265-params") + 1] and "bt709" in xs
    sv = video_args(ENCODERS["libsvtav1"], 28, Options(speed="slow"), HD_SDR, False)
    assert sv[sv.index("-preset") + 1] == "4" and sv[sv.index("-g") + 1] == "240" and sv[sv.index("-crf") + 1] == "28"
    assert video_args(ENCODERS["hevc_nvenc"], 22, Options(speed="fast"), HD_SDR, False)[3] == "p5"


def test_footage_keeps_bit_depth_and_color_tags():
    drone8 = {**HD_SDR, "codec": "h264"}
    a = video_args(ENCODERS["hevc_nvenc"], 24, Options(profile="footage"), drone8, False)
    assert a[a.index("-pix_fmt") + 1] == "yuv420p" and a[a.index("-profile:v") + 1] == "main"
    hlg = {**HD_SDR, "pix_fmt": "yuv420p10le", "bit_depth": 10, "color_primaries": "bt2020", "color_transfer": "arib-std-b67",
           "color_space": "bt2020nc"}
    b = video_args(ENCODERS["libx265"], 22, Options(profile="footage"), hlg, False)
    assert b[b.index("-pix_fmt") + 1] == "yuv420p10le" and b[b.index("-color_trc") + 1] == "arib-std-b67"
    # movies always go 10-bit (fewer banding artifacts at the same size)
    c = video_args(ENCODERS["hevc_nvenc"], 24, Options(), drone8, False)
    assert c[c.index("-pix_fmt") + 1] == "p010le"


def test_color_args_copy_source_tags():
    assert encoders.color_args(None, False) == encoders.SDR_COLOR
    pal = encoders.color_args({"color_primaries": "bt470bg", "color_transfer": "smpte170m", "color_space": "bt470bg"}, False)
    assert pal == ["-color_primaries", "bt470bg", "-color_trc", "smpte170m", "-colorspace", "bt470bg", "-color_range", "tv"]
    assert "-color_trc" not in encoders.color_args({"color_primaries": "bt709", "color_transfer": "unknown"}, False)
    # South Park rips: YUV tagged colorspace=gbr, everything else unknown -> ffmpeg "Invalid argument" if copied
    assert encoders.color_args({"color_space": "gbr", "color_transfer": "unknown", "color_primaries": "unknown"}, False) == encoders.SDR_COLOR
    assert "gbr" not in encoders.color_args({"color_space": "gbr", "color_primaries": "bt709"}, False)


def test_1080p_cap():
    assert video_filter(UHD_HDR, Options(cap_1080p=True)) == "scale=w=1920:h=-2:flags=lanczos"
    assert video_filter(UHD_HDR, Options()) is None
    assert video_filter(HD_SDR, Options(cap_1080p=True)) is None
    from reeldeal.actions import cap_size
    assert cap_size({"width": 3840, "height": 2160}) == (1920, 1080)
    assert cap_size({"width": 3840, "height": 1600}) == (1920, 800)
    assert cap_size({"width": 4096, "height": 1716}) == (1920, 804)


def test_q_search_per_scale():
    av1 = ENCODERS["libsvtav1"]
    assert next_q(av1, {}, 28, 3) == 28
    assert next_q(av1, {28: True}, 28, 3) == 31
    assert next_q(av1, {28: True, 31: False}, 28, 3) is None
    assert next_q(av1, {62: True}, 62, 3) is None  # past the top of the scale
    assert next_q(av1, {2: False}, 2, 3) == 1.0     # SVT-AV1's crf starts at 1
    assert encoders.q_step(av1) == 3 and encoders.q_step(ENCODERS["hevc_nvenc"]) == 2


def test_av1_player_check():
    setups = [{"name": "Den", "player": "roku_ultra"}, {"name": "Shield", "player": "nvidia_shield"},
              {"name": "Apple", "player": "apple_tv_4k"}]
    probs = encoders.codec_problems("av1", setups)
    levels = {p["setup"]: p["level"] for p in probs}
    assert levels.get("Shield") == "bad" and levels.get("Den") == "test"
    assert encoders.codec_problems("hevc", setups) == []


# ---------------------------------------------------------------- stream plans
AUD = [{"codec": "truehd", "channels": 8, "default": True, "language": "eng", "bitrate": 4_000_000},
       {"codec": "eac3", "channels": 6, "default": False, "language": "fra", "bitrate": 768_000},
       {"codec": "ac3", "channels": 2, "default": False, "language": "eng", "commentary": True, "bitrate": 192_000}]
SUBS = [{"kind": "text", "forced": False}, {"kind": "image", "forced": True}, {"kind": "image", "forced": False}]


def test_stream_plan_all():
    m = media(HD_SDR, AUD, SUBS)
    sp = streams.plan(m, "a.mkv")
    assert sp.maps == ["-map", "0"] and sp.audio_count == 3 and sp.default_audio is None and not sp.added_dd
    sp = streams.plan(m, "a.mkv", add_dd=True)
    assert sp.maps[:6] == ["-map", "0:v", "-map", "0:a:0", "-map", "0:a"] and sp.audio_count == 4 and sp.added_dd == "Dolby Digital 5.1"
    assert "7.1" in sp.note
    sp = streams.plan(m, "a.mp4")
    assert sp.maps == ["-map", "0:v", "-map", "0:a?", "-map", "0:s?"] and sp.args[-2:] == ["-movflags", "+faststart"]


def test_stream_plan_main_dd_and_strip():
    m = media(HD_SDR, AUD, SUBS)
    sp = streams.plan(m, "a.mkv", audio_mode="main_dd", subs_mode="strip")
    assert sp.maps == ["-map", "0:v", "-map", "0:a:0", "-map", "0:a:0", "-map", "0:s:1", "-map", "0:t?", "-map", "0:d?"]
    assert sp.audio_count == 2 and sp.default_audio == 0 and sp.added_dd == "Dolby Digital 5.1"
    assert sp.kept_bps == 640_000 + 4_000_000 + 20_000
    assert "2 other sound track(s)" in sp.dropped and "2 subtitle track(s)" in sp.dropped
    # an English DD 5.1 already there: keep it instead of making another
    aud = AUD + [{"codec": "ac3", "channels": 6, "default": False, "language": "eng", "bitrate": 640_000}]
    sp = streams.plan(media(HD_SDR, aud), "a.mkv", audio_mode="main_dd")
    assert sp.maps[:6] == ["-map", "0:v", "-map", "0:a:3", "-map", "0:a:0"] and not sp.added_dd and sp.audio_count == 2
    # main track is already DD: just it
    sp = streams.plan(media(HD_SDR, [{"codec": "ac3", "channels": 6, "default": True, "bitrate": 640_000}]), "a.mkv", audio_mode="main_dd")
    assert sp.audio_count == 1 and sp.maps[:4] == ["-map", "0:v", "-map", "0:a:0"]


def test_stream_plan_footage_keeps_everything():
    sp = streams.plan(media(HD_SDR, [{"codec": "aac", "channels": 2, "default": True, "bitrate": 128_000}]), "DJI_0001.MP4",
                      audio_mode="main_dd", subs_mode="strip", footage=True)
    assert sp.maps == ["-map", "0"] and sp.args == ["-movflags", "+faststart"] and sp.audio_count == 1


# ---------------------------------------------------------------- estimates
def test_estimate_basis_and_ordering():
    f = file(media(UHD_HDR))
    est = {e: estimate_for(f, Options.parse({"codec": c, "hardware": h}))
           for e, (c, h) in {"hevc_nvenc": ("hevc", "gpu"), "libx265": ("hevc", "cpu"), "av1_nvenc": ("av1", "gpu"),
                             "libsvtav1": ("av1", "cpu")}.items()}
    assert all(e["basis"] == "ballpark" and e["problem"] is None for e in est.values())
    assert est["libsvtav1"]["est_bytes"] < est["av1_nvenc"]["est_bytes"] < est["hevc_nvenc"]["est_bytes"]
    assert est["libx265"]["est_seconds"] > 3 * est["hevc_nvenc"]["est_seconds"]
    sizes = [estimate_for(f, Options(preset=p))["est_bytes"] for p in encoders.PRESET_ORDER]
    assert sizes == sorted(sizes, reverse=True)  # Archive biggest ... Compact smallest
    assert estimate_for(f, Options(cap_1080p=True))["est_bytes"] < 0.6 * est["hevc_nvenc"]["est_bytes"]
    assert any("1080p" in w for w in estimate_for(f, Options(cap_1080p=True))["warnings"])


def test_estimate_measured_scaled_and_calibrated(tmp_path):
    f = file(media(HD_SDR))
    s = {"passed": 1, "preset": "excellent", "encoder": "hevc_nvenc", "cq": 22,
         "detail": {"options": {"speed": "balanced", "cap_1080p": False}, "video_bps": 5_000_000}}
    m = estimate_for(f, Options(), samples=[s])
    assert m["basis"] == "measured" and m["est_video_mbps"] == 5.0 and m["accuracy"] == 0.10
    x = estimate_for(f, Options(hardware="cpu"), samples=[s])
    assert x["basis"] == "scaled" and x["est_video_mbps"] == round(5.0 * 0.88, 2)
    old = {**s, "detail": {"tries": [{"cq": 22, "video_bps": 4_000_000}]}}  # a 0.2.0 sample row
    assert estimate_for(f, Options(), samples=[old])["est_video_mbps"] == 4.0
    assert estimate_for(f, Options(preset="good"), samples=[s])["basis"] == "ballpark"
    (tmp_path / "calibration.json").write_text(json.dumps({"encoders": {"libx265": {"size": 0.8, "speed": {"HD": 3.0},
                                                                                     "q": {"excellent": 19}}}}))
    fac = Factors.load(tmp_path)
    c = estimate_for(f, Options(hardware="cpu"), fac)
    assert c["basis"] == "calibrated" and fac.start_q("libx265", "excellent") == 19 and fac.start_q("libx265", "good") == 25  # 19 + (26 - 20): keeps the default spacing
    assert fac.speed("libx265", "HD") == 3.0 and fac.speed("libx265", "4K") == 0.5
    assert Factors.load(tmp_path / "nope").calibrated() is False


def test_estimate_problems():
    f = file(media({**UHD_HDR, "dolby_vision": {"profile": 5}}))
    assert "profile 5" in estimate_for(f, Options())["problem"]
    shield = [{"name": "Shield", "player": "nvidia_shield"}]
    p = estimate_for(file(media(HD_SDR)), Options(codec="av1"), setups=shield)
    assert p["problem"] and "AV1" in p["problem"]
    assert estimate_for(file({"ok": False}), Options())["problem"]


def test_schedule_hybrid_uses_both_lanes():
    gpu = [{"est_seconds": 1000, "lane": "gpu"}] * 4
    cpu = [{"est_seconds": 3000, "lane": "cpu"}] * 4
    alone, lanes = schedule(gpu, 1, 1)
    assert alone == 4000 and set(lanes) == {"gpu"}
    both, lanes = schedule(gpu, 1, 1, cpu)
    assert both == 3000 and lanes.count("cpu") == 1
    assert schedule([], 1, 1) == (0, [])


# ---------------------------------------------------------------- builders (command only, nothing runs)
class _FakeRunner:
    def __init__(self, conn, data_dir):
        self._conn, self.data_dir = conn, data_dir


def _ctx(tmp_path, m, params, path="P:\\Movies\\Movie (2020).mkv", lane=None, setups=None):
    from reeldeal.config import Settings
    from reeldeal.jobs import Ctx
    conn = db.connect(tmp_path / "t.db")
    s = Settings(tmp_path)
    s.data["setups"] = setups or []
    job = {"id": 1, "action": "shrink", "params": params, "lane": lane}
    return Ctx(job=job, file=file(m, path=path), work=tmp_path / "w", settings=s, runner=_FakeRunner(conn, tmp_path))


def test_build_shrink_commands(tmp_path, monkeypatch):
    from reeldeal import actions
    monkeypatch.setattr(actions, "_ffmpeg", lambda: "ffmpeg")
    plan = actions.build_shrink(_ctx(tmp_path, media(UHD_HDR, AUD, SUBS), {"codec": "hevc", "hardware": "cpu", "preset": "great",
                                                                             "cap_1080p": True, "audio": "main_dd", "subs": "strip"}))
    ch = plan.chunked
    assert ch.video_args[ch.video_args.index("-c:v") + 1] == "libx265" and ch.video_args[ch.video_args.index("-crf") + 1] == "23"
    assert ch.vf.startswith("scale=w=1920")
    assert ch.mux_maps == ["-map", "1:v?", "-map", "1:a:0", "-map", "1:a:0", "-map", "1:s:1", "-map", "1:t?", "-map", "1:d?",
                           "-map", "-1:v:0"]
    assert "ac3" in ch.mux_args and "hvc1" not in ch.mux_args
    # hybrid: the lane the runner picked decides the encoder
    plan = actions.build_shrink(_ctx(tmp_path, media(HD_SDR), {"codec": "av1", "hardware": "hybrid"}, lane="cpu"))
    assert plan.chunked.video_args[1] == "libsvtav1"
    # plain MKV keep-everything: the whole source minus the main picture
    plan = actions.build_shrink(_ctx(tmp_path, media(HD_SDR), {}))
    assert plan.chunked.mux_maps == ["-map", "1", "-map", "-1:v:0"]
    # MP4 HEVC gets the hvc1 tag Apple players want; AV1 doesn't
    plan = actions.build_shrink(_ctx(tmp_path, media(HD_SDR), {}, path="P:\\x\\Film.mp4"))
    assert plan.chunked.mux_args[-2:] == ["-tag:v:0", "hvc1"] and "+faststart" in plan.chunked.mux_args
    plan = actions.build_shrink(_ctx(tmp_path, media(HD_SDR), {"codec": "av1"}, path="P:\\x\\Film.mp4"))
    assert "hvc1" not in plan.chunked.mux_args
    with pytest.raises(JobError, match="AV1 won't play"):
        actions.build_shrink(_ctx(tmp_path, media(HD_SDR), {"codec": "av1"}, setups=[{"name": "Shield", "player": "nvidia_shield"}]))


def test_shrink_uses_matching_sample_q(tmp_path, monkeypatch):
    from reeldeal import actions
    monkeypatch.setattr(actions, "_ffmpeg", lambda: "ffmpeg")
    ctx = _ctx(tmp_path, media(HD_SDR), {"hardware": "cpu"})
    base = {"file_id": 1, "job_id": 1, "file_size": ctx.file["size"], "file_mtime": 1.0, "created": 1.0, "preset": "excellent",
            "target": 95.0, "passed": 1, "model": "vmaf", "approximate": 0, "vmaf_mean": 95.5, "vmaf_p5": 93.0, "vmaf_min": 90.0}
    db.sample_add(ctx.runner._conn, {**base, "encoder": "hevc_nvenc", "cq": 25, "detail": {"options": {"speed": "balanced"}}})
    db.sample_add(ctx.runner._conn, {**base, "encoder": "libx265", "cq": 21, "detail": {"options": {"speed": "balanced"}}})
    enc = ENCODERS["libx265"]
    assert actions.shrink_q(ctx, enc, Options(hardware="cpu"))[0] == 21
    assert actions.shrink_q(ctx, ENCODERS["hevc_nvenc"], Options())[0] == 25
    assert actions.shrink_q(ctx, ENCODERS["libsvtav1"], Options(codec="av1", hardware="cpu"))[0] == 28  # no sample: default


# ---------------------------------------------------------------- API
def test_encoders_and_estimate_api(tmp_path):
    from fastapi.testclient import TestClient
    from reeldeal.web.server import create_app
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"setups": [{"id": "s", "name": "Shield", "player": "nvidia_shield",
                                                                 "tv": {}}]}), encoding="utf-8")
    app = create_app(data)
    conn = db.connect(data / "library.db")
    for i, (m, attn) in enumerate([(media(UHD_HDR), ["shrinkable"]), (media(HD_SDR), ["shrinkable"]), (media(HD_SDR), [])], 1):
        conn.execute("INSERT INTO files (id, root, path, display_path, size, mtime, status, media, analysis, row, name, scanned_at) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (i, "P:\\", f"P:\\m{i}.mkv", f"P:\\m{i}.mkv", m["size"], 1.0, "ok", json.dumps(m), "{}",
                      json.dumps({"status": "ok", "attention": attn}), "{}", 0))
    conn.commit()
    H = {"X-ReelDeal": "1"}
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        r = c.get("/api/encoders", headers=H).json()
        assert [p["id"] for p in r["presets"]] == list(encoders.PRESET_ORDER) and r["calibrated"] is False
        assert r["defaults"]["codec"] == "hevc"
        r = c.post("/api/estimate", json={"tag": "shrinkable", "preset": "great"}, headers=H).json()
        assert r["totals"]["count"] == 2 and r["totals"]["savings"] > 0 and r["totals"]["basis"] == ["ballpark"]
        assert {it["file_id"] for it in r["items"]} == {1, 2}
        r = c.post("/api/estimate", json={"file_ids": [1, 2, 3], "hardware": "hybrid"}, headers=H).json()
        assert r["totals"]["count"] == 3 and {it["lane"] for it in r["items"]} <= {"gpu", "cpu"}
        assert r["totals"]["wall_seconds"] <= r["totals"]["est_seconds"]
        r = c.post("/api/estimate", json={"file_ids": [2], "codec": "av1"}, headers=H).json()
        assert r["totals"]["count"] == 0 and "AV1" in r["items"][0]["problem"]
        assert c.post("/api/estimate", json={"file_ids": [1], "preset": "bogus"}, headers=H).status_code == 400
        assert c.post("/api/estimate", json={}, headers=H).status_code == 400


# ---------------------------------------------------------------- calibration
def test_calibration_fit_and_guards():
    from datetime import datetime
    from reeldeal import calibrate
    for e in ENCODERS:
        g = calibrate.grid(e)
        assert len(g) == 5 and g == sorted(g) and g[0] >= 1 and g[-1] <= ENCODERS[e].q_max
    assert calibrate.plex_time(datetime(2026, 12, 10, 19, 0)) and calibrate.plex_time(datetime(2026, 12, 10, 23, 59))
    assert not calibrate.plex_time(datetime(2026, 12, 11, 0, 5)) and not calibrate.plex_time(datetime(2026, 12, 10, 18, 59))
    assert calibrate.deadline("06:30", datetime(2026, 12, 11, 0, 10)) == datetime(2026, 12, 11, 6, 30)
    assert calibrate.deadline("06:30", datetime(2026, 12, 10, 18, 0)) == datetime(2026, 12, 11, 6, 30)

    def pts(key, enc, rows, bucket="HD"):
        return [{"key": key, "encoder": enc, "q": q, "mean": m, "video_bps": b, "bucket": bucket,
                 "enc_seconds": 10.0, "media_seconds": 40.0} for q, m, b in rows]
    runs = (pts("a", "hevc_nvenc", [(18, 98, 20e6), (22, 96, 10e6), (26, 92, 5e6), (30, 88, 3e6), (34, 84, 2e6)])
            + pts("a", "libx265", [(16, 98, 16e6), (20, 96, 8e6), (24, 92, 4e6), (28, 88, 2.4e6), (32, 84, 1.6e6)])
            + [{"key": "a", "encoder": "libsvtav1", "q": 40, "error": "boom"}])
    cal = calibrate.fit(runs)
    h, x = cal["encoders"]["hevc_nvenc"], cal["encoders"]["libx265"]
    assert h["size"] == 1.0 and x["size"] == pytest.approx(0.8, abs=0.01)
    assert h["q"]["excellent"] == pytest.approx(23.0, abs=0.01) and h["q"]["archive"] == pytest.approx(20.0, abs=0.01)
    assert h["speed"] == {"HD": 4.0} and "libsvtav1" not in cal["encoders"]
    assert cal["preset_scale"]["excellent"] == 1.0 and cal["preset_scale"]["compact"] < cal["preset_scale"]["good"] < 1
    assert calibrate._at_target(pts("a", "x", [(1, 90, 1e6), (2, 89, 1e6)]), 95) is None  # not bracketed
    f = Factors({"encoders": {"libsvtav1": {"q": {"great": 31.6}}}})
    assert f.start_q("libsvtav1", "great") == 32.0  # whole numbers: SVT-AV1's crf is an int


# ---------------------------------------------------------------- real shrinks with the new encoders (tiny clips)
import shutil as _sh
import subprocess as _sp
import time as _t

_FF = _sh.which("ffmpeg")


def _enc_available(name):
    return bool(_FF) and f" {name} " in _sp.run([_FF, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


@pytest.mark.parametrize("codec,hw,ext,encname", [("hevc", "cpu", ".mkv", "libx265"), ("av1", "cpu", ".mp4", "libsvtav1"),
                                                   ("av1", "gpu", ".mkv", "av1_nvenc")])
def test_real_shrink_each_encoder(tmp_path, codec, hw, ext, encname):
    if not _enc_available(encname) or not _sh.which("ffprobe"):
        pytest.skip(f"no {encname} here")
    from reeldeal.config import Settings
    from reeldeal.jobs import JobRunner
    from reeldeal.scanner import Scanner
    root = tmp_path / "share"
    movie = root / f"Fat Film (2001){ext}"
    root.mkdir()
    _sp.run([_FF, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=6", "-f", "lavfi",
             "-i", "sine=duration=6", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "8", "-c:a", "aac", "-ac", "2", str(movie)],
            check=True)
    s = Settings(tmp_path)
    s.data["scan"]["min_size_mb"] = 0
    s.data["setups"] = []
    s.data["sources"] = [{"display": str(root), "path": str(root), "enabled": True}]
    sc = Scanner(tmp_path / "t.db", s)
    sc.start(s["sources"])
    sc.wait(60)
    conn = db.connect(tmp_path / "t.db")
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    r = JobRunner(tmp_path / "t.db", s, tmp_path)
    r.rescan = sc.rescan_one
    r.start()
    try:
        job = r.submit(fid, "shrink", {"codec": codec, "hardware": hw, "preset": "compact"})
        end = _t.time() + 240
        while _t.time() < end and r.get(job["id"])["state"] not in ("done", "failed", "cancelled"):
            _t.sleep(0.2)
        j = r.get(job["id"])
        assert j["state"] == "done", (j["error"], j.get("log_tail"))
        assert j["result"]["encoder"] == encname and j["lane"] == hw
        after = db.get(conn, fid)
        assert after["media"]["video"]["codec"] == codec and after["media"]["video"]["bit_depth"] == 10
        assert len(after["media"]["audio"]) == 1
    finally:
        r.stop()


def test_factors_fill_gaps_in_order():
    f = Factors({"encoders": {"hevc_nvenc": {"q": {"archive": 25.4, "excellent": 29.6, "great": 31.5, "good": 32.5}}},
                 "preset_scale": {"archive": 1.7, "excellent": 1.0, "great": 0.73, "good": 0.44}})
    qs = [f.start_q("hevc_nvenc", p) for p in encoders.PRESET_ORDER]
    assert qs == [25, 30, 32, 32, 36] and qs == sorted(qs)  # compact = good + (31 - 28)
    sc = [f.preset_scale(p) for p in encoders.PRESET_ORDER]
    assert sc == sorted(sc, reverse=True) and sc[-1] == pytest.approx(0.44 * 0.48 / 0.6)
    assert f.start_q("av1_nvenc", "great") == 34  # uncalibrated encoder: defaults
