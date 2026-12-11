"""Analysis checked against ffprobe snapshots of real files from the library."""


def setup(analysis, sid):
    return next(c for c in analysis["playback"] if c["setup_id"] == sid)


def test_all_fixtures_load(lib):
    assert len(lib) >= 14


def test_pulp_fiction_dv7_remux(lib):
    m, n, a = lib["pulp_fiction_dv7_remux"]
    v = m["video"]
    assert (n["title"], n["year"], n["kind"]) == ("Pulp Fiction", 1994, "movie")
    assert v["dolby_vision"]["profile"] == 7 and v["dolby_vision"]["label"] == "7.6" and v["dolby_vision"]["has_el"]
    assert v["hdr_base"] == "HDR10" and v["resolution"] == "4K" and v["bit_depth"] == 10
    assert [x["name"] for x in m["audio"]] == ["DTS-HD Master Audio", "FLAC", "DTS-HD Master Audio"]
    assert m["audio"][0]["lossless"] and m["audio"][0]["default"]
    assert len(m["subtitles"]) == 73 and sum(s["kind"] == "image" for s in m["subtitles"]) == 26
    assert setup(a, "samsung")["sound_status"] == "audio_convert"   # Samsung can't decode DTS
    assert setup(a, "vizio")["sound_status"] == "test"              # unknown for the Vizio
    pic = setup(a, "vizio")["picture"]["text"]
    assert "Dolby Vision 7" in pic and "HDR10" in pic  # Rokus ignore P7, show the HDR10 layer
    assert any("buffer" in nt["text"] for nt in setup(a, "samsung")["notes"])
    assert a["estimate"]["verdict"] == "shrink_fix" and a["estimate"]["savings"] > 40e9


def test_cars2_free_fix(lib):
    m, n, a = lib["cars2_hdr10_truehd"]
    assert m["audio"][0]["name"] == "Dolby TrueHD Atmos" and m["audio"][0]["atmos"]
    assert m["video"]["hdr_base"] == "HDR10" and m["video"]["hdr10plus"] is False
    for sid in ("vizio", "samsung"):
        c = setup(a, sid)
        assert c["sound_status"] == "audio_convert"
        assert any(nt["level"] == "good" and "track 2" in nt["text"] for nt in c["notes"])
    assert "free-fix" in a["attention"]
    assert [f["id"] for f in a["estimate"]["fixes"]] == ["default-track"]


def test_billy_madison_fake_hdr(lib):
    m, n, a = lib["billy_madison_upscale"]
    v = m["video"]
    assert v["bit_depth"] == 8 and v["color_transfer"] == "smpte2084" and v["hdr_base"] == "PQ"
    ids = {f["id"] for f in a["flags"]}
    assert {"fake-hdr", "full-range-hdr", "upscaled"} <= ids
    assert "fib-hdr" not in ids  # it IS flagged as HDR - just badly
    assert setup(a, "vizio")["sound_status"] == "audio_convert"  # AAC 5.1 on a Roku


def test_goonies_is_broken(lib):
    m, n, a = lib["goonies_broken"]
    assert not m["ok"] and m["video"] is None
    assert a["estimate"]["verdict"] == "broken" and a["attention"] == ["broken"]
    assert all(c["status"] == "broken" for c in a["playback"])
    assert "bare EAC3" in a["flags"][0]["text"]


def test_inside_out_stale_tag_ignored(lib):
    m, n, a = lib["inside_out2_hevc_ddp"]
    assert m["video"]["bitrate_source"] == "estimated"  # the 9.7 Mbps tag is bigger than the file
    assert 2.5e6 < m["video"]["bitrate"] < 3.5e6
    assert a["estimate"]["verdict"] == "leave"
    assert all(c["status"] == "direct" for c in a["playback"])


def test_zootopia_and_toy_story_premium_hdr(lib):
    for key in ("zootopia2_dv8_hdr10plus", "toy_story5_mp4_dv"):
        m, n, a = lib[key]
        v = m["video"]
        assert v["dolby_vision"]["label"] == "8.1" and v["hdr10plus"] is True
        assert a["estimate"]["verdict"] == "leave_premium"
        assert setup(a, "samsung")["status"] == "direct"
        assert "HDR10+" in setup(a, "samsung")["picture"]["text"]
        assert "Dolby Vision" in setup(a, "vizio")["picture"]["text"]


def test_monsters_inc_dual_default_and_fix(lib):
    m, n, a = lib["monsters_inc_dv_truehd"]
    assert sum(x["default"] for x in m["audio"]) == 2
    assert "dual-default" in {f["id"] for f in a["flags"]}
    assert a["estimate"]["verdict"] == "fix"  # fix it, don't shrink (would drop Dolby Vision)


def test_episodes_named_by_show_folder(lib):
    expect = {
        "married_children_episode": ("Married with Children", 0, 8),
        "goldbergs_episode": ("The Goldbergs", 5, 20),
        "south_park_episode": ("South Park", 1, 1),
    }
    for key, (show, s, e) in expect.items():
        m, n, a = lib[key]
        assert (n["kind"], n["show"], n["season"], n["episode"]) == ("episode", show, s, e), key


def test_simple_files_direct_play(lib):
    for key in ("goldbergs_episode", "south_park_episode", "married_children_episode"):
        m, n, a = lib[key]
        assert all(c["status"] == "direct" for c in a["playback"]), key


def test_dts_core_on_samsung(lib):
    m, n, a = lib["elf_on_shelf_dts"]
    assert m["audio"][0]["name"] == "DTS" and not m["audio"][0]["lossless"]
    assert setup(a, "samsung")["sound_status"] == "audio_convert"
    assert a["estimate"]["fixes"][0]["id"] == "add-dd"


def test_sizes_match_windows_explorer(lib):
    m, n, a = lib["pulp_fiction_dv7_remux"]
    assert a["summary"]["lines"][0].startswith("83.5 GB")
