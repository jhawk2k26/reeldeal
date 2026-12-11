"""Fix advice follows the TVs this install has set up - no hardcoded rooms."""

from reeldeal.analysis.devices import check_all
from reeldeal.analysis.estimate import estimate


def _dv5(size=30 * 1024 ** 3):
    return {
        "ok": True, "duration": 7200, "size": size, "container": "Matroska",
        "video": {"codec": "hevc", "name": "HEVC", "resolution": "4K", "width": 3840, "height": 2160, "display_width": 3840,
                  "fps": 24.0, "bit_depth": 10, "chroma": "4:2:0", "bitrate": 30_000_000, "hdr_base": "SDR",
                  "dolby_vision": {"profile": 5, "label": "5", "fallback": None}, "hdr10plus": False, "interlaced": False},
        "audio": [{"n": 1, "codec": "eac3", "name": "Dolby Digital Plus", "channels": 6, "channels_label": "5.1", "atmos": False,
                   "lossless": False, "bitrate": 640_000, "default": True, "language": "eng", "commentary": False}],
        "subtitles": [], "bitrate": 31_000_000,
    }


def _tv(name, dv, player="roku_streaming_stick_4k"):
    return {"id": name.lower().replace(" ", "-"), "name": name, "player": player,
            "tv": {"dolby_vision": dv, "hdr10plus": None, "hlg": True, "dts": None}, "network": "wired"}


def _est(media, setups):
    return estimate(media, check_all(media, setups), [])


def test_dv5_fix_only_when_a_tv_shows_it_wrong():
    m = _dv5()
    est = _est(m, [_tv("Den", True)])                      # DV TV: DV5 is fine, no conversion pushed
    assert not any(f["id"] == "dv5-hdr10" for f in est["fixes"])
    assert "Dolby Vision" in est["label"] or est["verdict"].startswith("leave")  # shrinking would lose DV
    est = _est(m, [_tv("Den", True), _tv("Bedroom", False, "roku_express_4k")])
    fix = next(f for f in est["fixes"] if f["id"] == "dv5-hdr10")
    assert "Bedroom shows correct colors" in fix["label"] and "Samsung" not in fix["label"]
    assert "plain HDR10" in fix["label"]                     # warns the DV TV loses Dolby Vision
    est = _est(m, [_tv("Bedroom", False, "roku_express_4k"), _tv("Garage", False, "roku_express_4k")])
    fix = next(f for f in est["fixes"] if f["id"] == "dv5-hdr10")
    assert "both your TVs show correct colors" in fix["label"] and "plain HDR10" not in fix["label"]


def test_no_tvs_means_no_device_fixes():
    est = _est(_dv5(), [])
    assert est["fixes"] == []


def test_audio_fix_names_the_tvs_and_assumes_no_specific_gpu():
    m = _dv5()
    m["video"]["dolby_vision"] = None
    m["video"]["hdr_base"] = "HDR10"
    m["audio"] = [dict(m["audio"][0], codec="aac", name="AAC")]
    est = _est(m, [_tv("Den", True)])
    fix = next(f for f in est["fixes"] if f["id"] == "add-dd")
    assert "Den" in fix["label"] and "Roku" not in fix["label"]
    assert "5080" not in est["assumes"] and "Samsung" not in str(est)
