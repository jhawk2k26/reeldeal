"""The web API end to end: the localhost/header guards, sources, a real scan through the API,
the library/dashboard/file endpoints, and that every tooltip key the analysis or the UI can
ask for actually exists in the glossary."""

import json
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reeldeal import db
from reeldeal.analysis.devices import EXAMPLE_SETUPS
from reeldeal.web.server import create_app, host_only

ROOT = Path(__file__).resolve().parent.parent
GLOSSARY = json.loads((ROOT / "reeldeal" / "glossary.json").read_text(encoding="utf-8"))
APP_JS = (ROOT / "reeldeal" / "web" / "static" / "app.js").read_text(encoding="utf-8")
H = {"X-ReelDeal": "1"}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg + ffprobe")


@pytest.fixture()
def app(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps({"scan": {"min_size_mb": 0}, "setups": EXAMPLE_SETUPS}), encoding="utf-8")
    return create_app(data)


@pytest.fixture()
def client(app):
    with TestClient(app, base_url="http://127.0.0.1:8795") as c:
        yield c


def test_host_parsing():
    assert host_only("127.0.0.1:8795") == "127.0.0.1"
    assert host_only("localhost") == "localhost"
    assert host_only("[::1]:8795") == "::1"
    assert host_only("[::1]") == "::1"
    assert host_only("evil.example:8795") == "evil.example"
    assert host_only(None) == ""


def test_status_pages_and_glossary(client):
    r = client.get("/api/status")
    assert r.status_code == 200
    assert r.json()["files"] == 0 and r.json()["scan"]["phase"] == "idle"
    page = client.get("/")
    assert page.status_code == 200 and "/static/app.js" in page.text
    for f in ("app.js", "app.css"):
        r = client.get(f"/static/{f}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert client.get("/api/glossary").json()["dolby-vision"]["term"] == "Dolby Vision"
    assert client.get("/api/dashboard").json()["files"] == 0


def test_only_answers_on_this_computer(app):
    for base in ("http://192.168.0.50:8795", "http://evil.example:8795", "http://testserver"):
        with TestClient(app, base_url=base) as c:
            assert c.get("/api/status").status_code == 403, base
    for base in ("http://localhost:8795", "http://[::1]:8795"):
        with TestClient(app, base_url=base) as c:
            assert c.get("/api/status").status_code == 200, base


def test_changes_need_the_header(client, tmp_path):
    assert client.post("/api/sources", json={"path": str(tmp_path)}).status_code == 403
    assert client.post("/api/scan", json={}).status_code == 403
    assert client.post("/api/sources", json={"path": str(tmp_path)}, headers=H).status_code == 200


def test_scan_paths_must_be_a_list(client, tmp_path):
    assert client.post("/api/sources", json={"path": str(tmp_path)}, headers=H).status_code == 200
    assert client.post("/api/scan", json={"paths": "not-a-list"}, headers=H).status_code == 400
    assert client.post("/api/scan", json={"paths": [123]}, headers=H).status_code == 400


def test_bad_sources(client, tmp_path):
    assert client.post("/api/sources", json={"path": "  "}, headers=H).status_code == 400
    r = client.post("/api/sources", json={"path": str(tmp_path / "not-there")}, headers=H)
    assert r.status_code == 400 and "connected" in r.json()["detail"]
    assert client.post("/api/scan", json={}, headers=H).status_code == 400  # nothing to scan yet
    assert client.get("/api/file/12345").status_code == 404


@needs_ffmpeg
def test_scan_through_the_api(client, app, library):
    r = client.post("/api/sources", json={"path": str(library)}, headers=H)
    assert r.status_code == 200 and len(r.json()["configured"]) == 1
    assert len(client.post("/api/sources", json={"path": str(library)}, headers=H).json()["configured"]) == 1  # no duplicates

    r = client.post("/api/scan", json={}, headers=H)
    assert r.status_code == 200 and r.json()["running"]
    assert client.post("/api/scan", json={}, headers=H).status_code == 409  # one scan at a time
    app.state.scanner.wait(180)
    snap = client.get("/api/scan").json()
    assert snap["phase"] == "done" and snap["errors"] == 0, snap  # a broken video is a finding, not a scan error
    assert snap["found"] == 5 and snap["incomplete"] == 1

    lib = client.get("/api/library").json()
    assert [s["id"] for s in lib["setups"]] == ["vizio", "samsung"]
    assert lib["setups"][0]["player"] == "Roku Streaming Stick 4K"
    by_file = {Path(r["path"]).name: r for r in lib["rows"]}
    ep = by_file["Cool Show S01E02.mkv"]
    assert ep["kind"] == "episode" and ep["show"] == "Cool Show" and (ep["season"], ep["episode"]) == (1, 2)
    aac = by_file["Other Film 1999 1080p.mp4"]
    assert aac["playback"] == {"vizio": "audio_convert", "samsung": "audio_convert"}
    assert "audio-convert" in aac["attention"]
    assert by_file["Broken Thing 2001.mkv"]["verdict"] == "broken"
    assert by_file["Half Downloaded 2024.mkv.!qB"]["verdict_label"] == "Still downloading"
    assert "Deleted Movie 2010.mp4" not in by_file  # $RECYCLE.BIN is skipped

    dash = client.get("/api/dashboard").json()
    assert (dash["files"], dash["movies"], dash["episodes"], dash["shows"], dash["incomplete"]) == (4, 3, 1, 1, 1)
    assert {"broken", "incomplete", "audio-convert"} <= {a["tag"] for a in dash["attention"]}
    assert sum(dash["per_setup"]["vizio"].values()) == 3  # the readable videos
    assert dash["all_direct"] == 2  # the HDR10 + AC-3 movie and the stereo-AAC episode
    assert dash["sources"][0]["path"] == str(library)

    hdr = by_file["Some.Movie.2020.2160p.HDR.x265.mkv"]
    d = client.get(f"/api/file/{hdr['id']}").json()
    assert d["media"]["video"]["resolution"] == "4K" and d["media"]["video"]["hdr_base"] == "HDR10"
    assert [c["setup_id"] for c in d["analysis"]["playback"]] == ["vizio", "samsung"]
    assert d["setups"] and "raw" not in d  # the big raw dump is only sent on request
    raw = client.get(f"/api/file/{hdr['id']}/raw").json()
    assert raw["streams"][0]["codec_name"] == "hevc"

    path = client.get("/api/sources").json()["configured"][0]["path"]
    r = client.patch("/api/sources", json={"path": path, "enabled": False}, headers=H)
    assert r.json()["configured"][0]["enabled"] is False
    assert client.post("/api/scan", json={}, headers=H).status_code == 400  # nothing ticked
    r = client.request("DELETE", "/api/sources", json={"path": path}, headers=H)
    assert r.json()["configured"] == [] and r.json()["removed_files"] == 5
    assert client.get("/api/library").json()["rows"] == [] and client.get("/api/status").json()["files"] == 0
    saved = json.loads((Path(client.get("/api/status").json()["data_dir"]) / "settings.json").read_text(encoding="utf-8"))
    assert saved == {"scan": {"min_size_mb": 0}, "setups": EXAMPLE_SETUPS}  # only what differs from the defaults is stored


def test_removing_a_source_forgets_its_files(client, app, tmp_path):
    keep, drop = tmp_path / "keep", tmp_path / "drop"
    keep.mkdir(), drop.mkdir()
    for d in (keep, drop):
        assert client.post("/api/sources", json={"path": str(d)}, headers=H).status_code == 200
    keep_root, drop_root = [s["path"] for s in client.get("/api/sources").json()["configured"]]
    data_dir = Path(client.get("/api/status").json()["data_dir"])

    def put(root, name, size):  # a scanned movie row, without needing ffmpeg
        path = str(Path(root) / name)
        row = {"path": path, "size": size, "status": "ok", "kind": "movie", "title": "Same Movie", "year": 2001}
        db.upsert(c, {"root": root, "path": path, "display_path": path, "size": size, "mtime": 1.0, "status": "ok",
                      "probe_version": 1, "analysis_version": 1, "name": {}, "row": row, "scanned_at": 1.0})

    c = db.connect(data_dir / "library.db", init=False)
    try:
        put(keep_root, "Same Movie 2001.mkv", 100)
        put(drop_root, "Same Movie 2001 1080p.mkv", 200)  # a duplicate of the movie above
        put(drop_root, "Other 1999.mkv", 300)
    finally:
        c.close()
    assert client.get("/api/status").json()["files"] == 3
    assert len(client.get("/api/dashboard").json()["duplicates"]) == 1

    app.state.scanner.state.running = True  # no removing a source mid-scan: the scan would write its rows back
    assert client.request("DELETE", "/api/sources", json={"path": drop_root}, headers=H).status_code == 409
    app.state.scanner.state.running = False
    assert client.get("/api/status").json()["files"] == 3

    r = client.request("DELETE", "/api/sources", json={"path": drop_root}, headers=H)
    assert r.status_code == 200 and r.json()["removed_files"] == 2
    assert [s["path"] for s in r.json()["configured"]] == [keep_root]
    assert [Path(x["path"]).name for x in client.get("/api/library").json()["rows"]] == ["Same Movie 2001.mkv"]
    dash = client.get("/api/dashboard").json()
    assert dash["files"] == 1 and dash["duplicates"] == []
    assert client.request("DELETE", "/api/sources", json={"path": drop_root}, headers=H).json()["removed_files"] == 0


def test_glossary_entries_are_complete():
    for key, e in GLOSSARY.items():
        assert set(e) == {"term", "plain", "why", "nerd"}, key
        assert all(e[f].strip() for f in e), key


def test_every_tooltip_has_a_glossary_entry(lib):
    used = set()
    for _media, _name, analysis in lib.values():  # what the analysis of real files asks for
        for c in analysis["playback"]:
            for part in [c["picture"], c["sound"], *c["notes"]]:
                if part and part.get("term"):
                    used.add(part["term"])
        used |= {f["term"] for f in analysis["flags"] if f.get("term")}
    # what the UI asks for: term("x"...), qi("x"), term: "x", return "x" in hdrTerm, map values, capName pairs
    used |= set(re.findall(r'\b(?:term|qi)\("([a-z0-9-]+)"', APP_JS))
    used |= set(re.findall(r'\bterm: "([a-z0-9-]+)"', APP_JS))
    hdr_fn = re.search(r"function hdrTerm\(label\) \{(.*?)\n\}", APP_JS, re.S).group(1)
    used |= set(re.findall(r'return "([a-z0-9-]+)";', hdr_fn))
    for m in re.finditer(r"const (?:CODEC_TERM|AUDIO_TERM) = \{([^}]*)\}", APP_JS):
        used |= set(re.findall(r':\s*"([a-z0-9-]+)"', m.group(1)))
    cap = re.search(r"const CAP_LABEL = \{(.*?)\};", APP_JS).group(1)
    used |= set(re.findall(r'\["[^"]+", "([a-z0-9-]+)"\]', cap))
    used |= {"dv-profile-5", "dv-profile-7", "dv-profile-8"}  # built as `dv-profile-${n}`
    missing = sorted(used - set(GLOSSARY))
    assert not missing, f"tooltips without a glossary entry: {missing}"
    assert len(used) > 40  # the scraping above really found the keys


def test_tv_setups_can_be_edited(client):
    r = client.get("/api/setups").json()
    assert [s["id"] for s in r["setups"]] == ["vizio", "samsung"] and {p["id"] for p in r["players"]} >= {"roku_express_4k", "other"}
    new = [{"id": "vizio", "name": "Living room", "player": "roku_ultra", "tv": {"dolby_vision": True, "dts": "maybe"}, "network": "wired"},
           {"name": "Living room", "player": "roku_express_4k", "tv": {}}]
    r = client.put("/api/setups", json={"setups": new}, headers=H)
    assert r.status_code == 200, r.text
    got = r.json()["setups"]
    assert [s["id"] for s in got] == ["vizio", "living-room"]  # existing id kept, duplicate name still gets a unique id
    assert got[0]["tv"] == {"dolby_vision": True, "hdr10plus": None, "hlg": None, "dts": None} and got[0]["network"] == "wired"
    assert client.put("/api/setups", json={"setups": [{"name": "", "player": "roku_ultra"}]}, headers=H).status_code == 400
    assert client.put("/api/setups", json={"setups": [{"name": "X", "player": "toaster"}]}, headers=H).status_code == 400
    assert client.put("/api/setups", json={"setups": new}).status_code == 403  # header guard
    assert client.put("/api/setups", json={"setups": []}, headers=H).json()["setups"] == []  # no TVs is allowed
    assert client.get("/api/dashboard").json()["setups"] == []


def test_new_installs_start_without_tvs(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1:8795") as c:
        assert c.get("/api/setups").json()["setups"] == []
