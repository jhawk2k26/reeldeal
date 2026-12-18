"""Phase 2.6: VMAF scoring, the target search, projection, and a real sample job (needs NVENC)."""

import shutil
import subprocess
import time

import pytest

from reeldeal import db
from reeldeal.sample import (PRESETS, next_cq, passes, percentile, project_size, score_window, score_frames,
                             segment_starts, vmaf_filter)

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(not FFMPEG or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


def _has(kind, name):
    if not FFMPEG:
        return False
    out = subprocess.run([FFMPEG, "-hide_banner", f"-{kind}"], capture_output=True, text=True).stdout
    return f" {name} " in out


needs_vmaf = pytest.mark.skipif(not _has("filters", "libvmaf"), reason="this ffmpeg has no libvmaf")


@pytest.mark.parametrize("codes,cancel", [([3221225480, 0], False), ([-1073741816, 3221225480], False),
                                          ([3221225480], True), ([1], False)])
def test_score_retry(tmp_path, codes, cancel):
    from threading import Event
    from types import SimpleNamespace
    from reeldeal.sample import Sampler, JobError

    calls = []
    def run(ctx, cmd, timeout):
        graph = cmd[cmd.index("-lavfi") + 1]
        assert ("n_threads=1:" if calls else "n_threads=16:") in graph
        name = graph.split("log_path=")[1]
        assert name not in calls
        rc = codes[len(calls)]
        calls.append(name)
        (tmp_path / name).write_text("partial" if rc else '{"frames":[{"frameNum":0,"metrics":{"vmaf":94,"vmaf_4k":96}}]}')
        if cancel:
            ctx.cancelled.set()
        return rc, ""

    sampler = Sampler.__new__(Sampler)
    sampler.ctx = SimpleNamespace(runner=SimpleNamespace(run_child=run), cancelled=Event(), work=tmp_path)
    sampler.ffmpeg, sampler.vf = "ffmpeg", None
    if codes[-1]:
        with pytest.raises(JobError, match="cancelled" if cancel else "Scoring a sample failed"):
            sampler._score(tmp_path / "enc", tmp_path / "ref", "results.json")
    else:
        assert sampler._score(tmp_path / "enc", tmp_path / "ref", "results.json")["vmaf"] == [94]
    assert len(calls) == len(codes)


def test_segments_and_stats():
    s = segment_starts(7200)
    assert len(s) == 6 and s[0] == 720 and s[-1] == 6480
    with pytest.raises(Exception, match="too short"):
        segment_starts(90)
    assert percentile([1, 2, 3, 4, 5], 50) == 3 and percentile([10], 5) == 10
    sc = score_frames([96, 97, 98, 80])
    assert sc["mean"] == 92.75 and sc["min"] == 80 and sc["frames"] == 4
    assert passes({"mean": 95.2, "p5": 92.1}, 95) and not passes({"mean": 95.2, "p5": 91.9}, 95)
    assert not passes({"mean": 94.9, "p5": 94}, 95)


def test_cq_search():
    assert next_cq({}, 22) == 22
    assert next_cq({22: True}, 22) == 24          # passed: try smaller
    assert next_cq({22: True, 24: False}, 22) is None  # bracketed: 22 wins
    assert next_cq({22: False}, 22) == 20         # failed: try bigger
    assert next_cq({22: False, 20: False}, 22) == 18
    assert next_cq({22: False, 20: False, 18: False}, 22) is None  # gave up after 3
    assert next_cq({22: True, 24: True, 26: True}, 22) is None


def test_projection():
    media = {"duration": 3600, "audio": [{"bitrate": 1_500_000}], "subtitles": [{"kind": "image"}]}
    base = project_size(media, 8_000_000, add_dd=False)
    assert base == int((8_000_000 + 1_500_000 + 20_000) * 3600 / 8 * 1.005)
    # stereo source: the new Dolby Digital track is 2.0 at 192k (0.2.0 always counted 640k)
    assert abs(project_size(media, 8_000_000, add_dd=True) - base - 192_000 * 3600 / 8 * 1.005) <= 1
    six = {**media, "audio": [{"bitrate": 1_500_000, "channels": 6}]}
    assert abs(project_size(six, 8_000_000, add_dd=True) - project_size(six, 8_000_000, add_dd=False)
               - 640_000 * 3600 / 8 * 1.005) <= 1
    assert set(PRESETS) == {"archive", "excellent", "great", "good", "compact"}
    assert [PRESETS[p]["target"] for p in ("archive", "excellent", "great", "good", "compact")] == [97, 95, 93, 90, 87]
    assert [PRESETS[p]["cq"] for p in ("excellent", "great", "good")] == [22, 25, 28]  # 0.2.0 starts unchanged


@needs_vmaf
def test_vmaf_self_vs_compressed(tmp_path):
    ref = tmp_path / "ref.mkv"
    bad = tmp_path / "bad.mkv"
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24:duration=3",
                    "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", str(ref)], check=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(ref), "-c:v", "libx264", "-crf", "45", str(bad)], check=True)
    identity = score_window(FFMPEG, ref, ref, tmp_path, "self.json")
    self_s = score_frames(identity["vmaf"])
    bad_s = score_frames(score_window(FFMPEG, bad, ref, tmp_path, "bad.json")["vmaf"])
    assert self_s["mean"] > 99 and self_s["frames"] == 72
    assert bad_s["mean"] < self_s["mean"] - 15
    assert identity["vmaf_4k"]  # both models scored in one pass


@needs_vmaf
@pytest.mark.usefixtures("hevc_nvenc")
def test_sample_job_end_to_end(tmp_path):
    from reeldeal.analysis.devices import EXAMPLE_SETUPS
    from reeldeal.config import Settings
    from reeldeal.jobs import JobRunner
    from reeldeal.scanner import Scanner

    root = tmp_path / "share"
    movie = root / "Long Film (2001).mkv"
    root.mkdir()
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=150",
                    "-f", "lavfi", "-i", "sine=duration=150", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
                    "-c:a", "ac3", str(movie)], check=True)
    settings = Settings(tmp_path)
    settings.data["scan"]["min_size_mb"] = 0
    settings.data["setups"] = EXAMPLE_SETUPS
    settings.data["sources"] = [{"display": str(root), "path": str(root), "enabled": True}]
    sc = Scanner(tmp_path / "t.db", settings)
    sc.start(settings["sources"])
    sc.wait(60)
    conn = db.connect(tmp_path / "t.db")
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    before = movie.stat().st_mtime, movie.stat().st_size
    r = JobRunner(tmp_path / "t.db", settings, tmp_path)
    r.start()
    try:
        job = r.submit(fid, "sample", {"preset": "great"})
        end = time.time() + 300
        while time.time() < end and r.get(job["id"])["state"] not in ("done", "failed", "cancelled"):
            time.sleep(0.1)
        j = r.get(job["id"])
        assert j["state"] == "done", (j["error"], j["log_tail"])
        res = j["result"]
        assert res["preset"] == "great" and res["target"] == 93 and res["model"] == "vmaf"
        assert res["passed"] and res["vmaf_mean"] >= 93 and res["projected_size"] > 0
        assert res["read"]["bytes"] > 0
        s = db.sample_latest(conn, fid, *before[::-1])
        assert s and s["cq"] == res["cq"] and len(s["detail"]["tries"]) >= 2 and len(s["detail"]["windows"]) == 6
        assert not (tmp_path / "work" / f"job-{job['id']}").exists()
        assert (movie.stat().st_mtime, movie.stat().st_size) == before  # never touches the original
        assert db.sample_latest(conn, fid, before[1] + 1, before[0]) is None  # a changed file = stale sample
    finally:
        r.stop()


def test_measured_sample_replaces_the_ballpark(lib):
    from reeldeal.analysis import analyze
    from reeldeal.analysis.devices import EXAMPLE_SETUPS

    media, name, _ = lib["pulp_fiction_dv7_remux"]
    ball = analyze(media, name, EXAMPLE_SETUPS)["estimate"]
    assert ball["basis"] == "ballpark" and ball["verdict"] in ("shrink", "shrink_fix") and ball["sample_candidate"]

    good = {"preset": "excellent", "target": 95.0, "cq": 24, "passed": 1, "vmaf_mean": 95.6, "vmaf_p5": 93.1,
            "vmaf_min": 88.0, "model": "vmaf_4k", "approximate": 1, "projected_size": 24 * 1024 ** 3, "created": 1.0}
    a = analyze(media, name, EXAMPLE_SETUPS, good)
    est = a["estimate"]
    assert est["basis"] == "measured" and est["est_size"] == 24 * 1024 ** 3
    assert est["savings"] == media["size"] - 24 * 1024 ** 3
    assert est["reason"].startswith("Measured:") and "VMAF 95.6" in est["reason"] and "approximate" in est["reason"]
    assert est["est_size_high"] == int(24 * 1024 ** 3 * 1.10)
    assert not est["sample_candidate"] and "sample-candidate" not in a["attention"]

    bad = {**good, "passed": 0, "cq": None}
    est = analyze(media, name, EXAMPLE_SETUPS, bad)["estimate"]
    assert est["verdict"] in ("leave", "fix") and "couldn't reach Excellent" in est["reason"]
    assert "shrinkable" not in analyze(media, name, EXAMPLE_SETUPS, bad)["attention"]


def test_encoder_and_scoring_guards():
    """Regressions found on the first real sample (Pulp Fiction, 2026-12-08)."""
    from reeldeal.sample import SHRINK_VIDEO_ARGS
    a = SHRINK_VIDEO_ARGS
    assert a[a.index("-maxrate") + 1] == "250M"  # without it NVENC caps VBR near 20 Mbps and ignores CQ
    f = vmaf_filter("x.json")
    assert "setpts=N/" in f and "PTS-STARTPTS" not in f  # pair frames by number, not by rounded timestamps


@pytest.mark.parametrize("payload", ["{", '{"frames":[]}', '{"frames":[{"frameNum":0,"metrics":{"vmaf":94}}]}',
                                     '{"frames":[{"frameNum":0,"metrics":{"vmaf":NaN,"vmaf_4k":93}}]}'])
def test_invalid_score_is_never_pooled(tmp_path, monkeypatch, payload):
    def run(cmd, **kwargs):
        name = cmd[cmd.index("-lavfi") + 1].split("log_path=")[1]
        (tmp_path / name).write_text(payload)
        return subprocess.CompletedProcess(cmd, 0, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Scoring a sample failed"):
        score_window("ffmpeg", "enc", "ref", tmp_path, "test.json")


def test_standalone_retry(tmp_path, monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        graph = cmd[cmd.index("-lavfi") + 1]
        calls.append(graph)
        path = tmp_path / graph.split("log_path=")[1]
        if len(calls) == 1:
            path.write_text("partial")
            return subprocess.CompletedProcess(cmd, -1073741816, stderr="")
        path.write_text('{"frames":[{"frameNum":0,"metrics":{"vmaf":94,"vmaf_4k":96}}]}')
        return subprocess.CompletedProcess(cmd, 0, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert score_window("ffmpeg", "enc", "ref", tmp_path, "test.json")["vmaf_4k"] == [96]
    assert len(calls) == 2 and "n_threads=16:" in calls[0] and "n_threads=1:" in calls[1]
