"""Playback rules for the non-Roku streamers and smart-TV Plex apps, on real-file snapshots."""

import copy

import pytest

from reeldeal.analysis import devices
from reeldeal.analysis.devices import GUESS, PLAYERS, check_setup

ALL_TV = {"dolby_vision": True, "hdr10plus": True, "hlg": True, "dts": True}
NEW = ("fire_tv_stick_4k_2023", "nvidia_shield", "apple_tv_4k", "lg_webos", "samsung_tizen")


def run(media, player, tv=None, network="wired"):
    return check_setup(media, {"id": "t", "name": "T", "player": player, "tv": tv or dict(ALL_TV), "network": network})


def media(lib, key):
    return copy.deepcopy(lib[key][0])


def test_every_player_has_every_capability():
    keys = set(PLAYERS["roku_streaming_stick_4k"]) - {"label", "dv_notes"}
    for pid, p in PLAYERS.items():
        missing = keys - set(p)
        assert not missing, (pid, missing)
        assert set(p["guessed"]) <= set(p), pid  # a guess must name a real capability


def test_new_players_offered_in_settings():
    assert set(NEW) <= set(PLAYERS)
    assert devices.validate_setups([{"name": "Den", "player": "nvidia_shield"}])[0]["player"] == "nvidia_shield"


def test_truehd_atmos_per_player(lib):
    m = media(lib, "cars2_hdr10_truehd")
    assert m["audio"][0]["codec"] == "truehd"
    for pid in ("fire_tv_stick_4k_2023", "nvidia_shield"):
        c = run(m, pid)
        assert c["sound_status"] == "test" and "receiver" in c["sound"]["text"], pid
    atv = run(m, "apple_tv_4k")
    assert atv["sound_status"] == "direct" and "Atmos part is lost" in atv["sound"]["text"] and GUESS in atv["sound"]["text"]
    for pid in ("lg_webos", "samsung_tizen", "roku_streaming_stick_4k"):
        assert run(m, pid)["sound_status"] == "audio_convert", pid
    # Free fix (the DD+ track) is still offered when the TrueHD track isn't a sure thing
    assert any(n["level"] == "good" for n in run(m, "nvidia_shield")["notes"])


def test_dts_hd_ma_per_player(lib):
    m = media(lib, "pulp_fiction_dv7_remux")
    shield = run(m, "nvidia_shield")
    assert shield["sound_status"] == "direct" and "lossless part goes through" in shield["sound"]["text"]
    fire = run(m, "fire_tv_stick_4k_2023")
    assert fire["sound_status"] == "direct" and "lossy DTS core" in fire["sound"]["text"] and GUESS in fire["sound"]["text"]
    assert run(m, "apple_tv_4k", {**ALL_TV, "dts": False})["sound_status"] == "direct"  # decoded on the box
    assert run(m, "samsung_tizen", {**ALL_TV, "dts": False})["sound_status"] == "audio_convert"
    assert run(m, "lg_webos", {**ALL_TV, "dts": None})["sound_status"] == "test"
    for pid in NEW:  # nobody does profile 7: everyone shows the HDR10 layer
        pic = run(m, pid)["picture"]["text"]
        assert "Dolby Vision 7" in pic and "HDR10" in pic, pid


def test_multichannel_aac(lib):
    m = media(lib, "billy_madison_upscale")
    assert m["audio"][0]["codec"] == "aac" and m["audio"][0]["channels"] > 2
    assert run(m, "roku_express_4k")["sound_status"] == "audio_convert"
    assert run(m, "fire_tv_stick_4k_2023")["sound_status"] == "direct"
    assert run(m, "apple_tv_4k")["sound_status"] == "direct"
    lg = run(m, "lg_webos")
    assert lg["sound_status"] == "direct" and GUESS in lg["sound"]["text"]


def test_dv8_hdr10plus(lib):
    m = media(lib, "zootopia2_dv8_hdr10plus")
    fire = run(m, "fire_tv_stick_4k_2023")
    assert fire["status"] == "direct" and "shows in Dolby Vision" in fire["picture"]["text"]
    atv = run(m, "apple_tv_4k")
    assert atv["status"] == "direct" and "reportedly shows the HDR10 layer" in atv["picture"]["text"]
    sam = run(m, "samsung_tizen")  # Samsung has no Dolby Vision: HDR10+ layer
    assert sam["status"] == "direct" and "HDR10+" in sam["picture"]["text"]
    shield = run(m, "nvidia_shield", {**ALL_TV, "dolby_vision": False})
    assert "HDR10 layer" in shield["picture"]["text"] and "HDR10+" not in shield["picture"]["text"]


def test_hdr10plus_note_names_the_streamer(lib):
    m = media(lib, "zootopia2_dv8_hdr10plus")
    m["video"]["dolby_vision"] = None
    shield = run(m, "nvidia_shield")
    assert any("Shield" in n["text"] and "doesn't pass HDR10+" in n["text"] for n in shield["notes"])
    assert run(m, "fire_tv_stick_4k_2023")["picture"]["text"].startswith("4K") and "HDR10+ picture" in run(m, "fire_tv_stick_4k_2023")["picture"]["text"]


def test_dv5(lib):
    m = media(lib, "zootopia2_dv8_hdr10plus")
    m["video"]["dolby_vision"]["profile"] = 5
    m["video"]["dolby_vision"]["label"] = "5"
    assert run(m, "nvidia_shield")["picture_status"] == "test"
    atv = run(m, "apple_tv_4k")
    assert atv["picture_status"] == "test" and "refusing" in atv["picture"]["text"]
    assert run(m, "samsung_tizen")["picture_status"] == "wrong"
    assert run(m, "lg_webos", {**ALL_TV, "dolby_vision": False})["picture_status"] == "wrong"


@pytest.mark.parametrize("codec,name,expect", [
    ("av1", "AV1", {"fire_tv_stick_4k_2023": "direct", "nvidia_shield": "video_convert", "apple_tv_4k": "video_convert",
                    "lg_webos": "test", "roku_streaming_stick_4k": "test"}),
    ("vp9", "VP9", {"fire_tv_stick_4k_2023": "direct", "nvidia_shield": "direct", "apple_tv_4k": "test",
                    "roku_streaming_stick_4k": "test"}),
    ("mpeg2video", "MPEG-2", {"fire_tv_stick_4k_2023": "direct", "lg_webos": "direct", "apple_tv_4k": "video_convert",
                              "roku_streaming_stick_4k": "video_convert"}),
])
def test_video_codecs(lib, codec, name, expect):
    m = media(lib, "south_park_episode")
    m["video"].update(codec=codec, name=name)
    for pid, status in expect.items():
        assert run(m, pid)["picture_status"] == status, pid


def test_hi10p(lib):
    m = media(lib, "tmnt1990_h264")
    m["video"]["bit_depth"] = 10
    assert run(m, "fire_tv_stick_4k_2023")["picture_status"] == "direct"  # Amazon lists H.264 High 10
    assert run(m, "nvidia_shield")["picture_status"] == "test"
    assert run(m, "apple_tv_4k")["picture_status"] == "video_convert"
    assert run(m, "roku_ultra")["picture_status"] == "video_convert"


def test_fire_tv_bitrate_ceiling(lib):
    m = media(lib, "pulp_fiction_dv7_remux")
    assert m["video"]["bitrate"] > 35e6
    c = run(m, "fire_tv_stick_4k_2023")
    assert c["picture_status"] == "test" and any("35 Mbps" in n["text"] for n in c["notes"])
    assert run(m, "nvidia_shield")["picture_status"] == "direct"  # no published ceiling, no note


def test_simple_episodes_direct_everywhere(lib):
    for key in ("goldbergs_episode", "south_park_episode", "married_children_episode"):
        m = media(lib, key)
        for pid in NEW:
            assert run(m, pid)["status"] == "direct", (key, pid)


def test_no_roku_wording_on_other_players(lib):
    for key in lib:
        m = lib[key][0]
        for pid in NEW:
            c = run(m, pid)
            text = " ".join([c["picture"]["text"], c["sound"]["text"], *(n["text"] for n in c["notes"])])
            assert "Roku" not in text, (key, pid, text)


def test_dv8_test_clip_result_overrides_the_rule(lib):
    m = media(lib, "zootopia2_dv8_hdr10plus")
    setup = {"id": "t", "name": "T", "player": "fire_tv_stick_4k_2023", "tv": dict(ALL_TV), "network": "wired"}
    no = check_setup(m, {**setup, "dv8_ok": False})
    assert no["status"] == "direct" and "test clip showed no Dolby Vision" in no["picture"]["text"]
    yes = check_setup(m, {**setup, "player": "apple_tv_4k", "dv8_ok": True})
    assert "test clip confirmed" in yes["picture"]["text"] and "reportedly" not in yes["picture"]["text"]


def test_validate_setups_keeps_dv8_ok():
    base = {"name": "Den", "player": "apple_tv_4k", "tv": {"dolby_vision": True}}
    assert devices.validate_setups([{**base, "dv8_ok": False}])[0]["dv8_ok"] is False
    assert "dv8_ok" not in devices.validate_setups([{**base, "dv8_ok": "yes"}])[0]
