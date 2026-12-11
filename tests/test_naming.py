"""Naming rules, each one taken from something the first full scan of P:\\ got wrong."""

import json

from reeldeal import db, naming
from reeldeal.analysis import analyze
from reeldeal.config import Settings
from reeldeal.probe import PROBE_VERSION
from reeldeal.scanner import ANALYSIS_VERSION, make_row, reanalyze

JOE_DIRT_2 = "P:\\Joe Dirt 2001 1080p BluRay DDP 5 1 10bit H 265-GRPA\\Joe.Dirt.2.Beautiful.Loser.2015.EXTENDED.1080p.BluRay.x264.AC3-GRP4.mp4"


def test_a_movie_file_name_beats_its_folder():
    n = naming.parse(JOE_DIRT_2, "P:\\")
    assert (n["kind"], n["title"], n["year"]) == ("movie", "Joe Dirt 2 Beautiful Loser", 2015)
    folder = "P:\\Short Circuit 1 And 2 1986,1988 1080p BluRay HEVC x265 5.1 GRPB\\"
    a = naming.parse(folder + "Short Circuit 1986 1080p BluRay HEVC x265 5.1 GRPB.mkv", "P:\\")
    b = naming.parse(folder + "Short Circuit 2 1988 1080p BluRay HEVC x265 GRPB.mkv", "P:\\")
    assert (a["title"], a["year"]) == ("Short Circuit", 1986)
    assert (b["title"], b["year"]) == ("Short Circuit 2", 1988)  # not a duplicate of the first


def test_all_lowercase_titles_are_tidied():
    assert naming.parse("P:\\Cars.2006.2160p.UHD.BluRay.x265-GRPC\\cars.2006.2160p.uhd.bluray.x265-grpc.mkv", "P:\\")["title"] == "Cars"
    assert naming.parse("P:\\happy.gilmore.1996.1080p.bluray.dd5.1.hevc.x265.grpd.mkv", "P:\\")["title"] == "Happy Gilmore"
    assert naming.parse("P:\\the.emoji.movie.2017.1080p.mkv", "P:\\")["title"] == "The Emoji Movie"
    assert naming.parse("P:\\Monsters, Inc. 2001 2160p UHD BDRip HEVC 10bit DV HDR TrueHD.7.1 Atmos GRP6.mkv", "P:\\")["title"] == "Monsters, Inc"


def test_samples_are_recognized():
    assert naming.is_sample("cars.2006.2160p.uhd.bluray.x265-grpc.sample.mkv", 190_000_000)
    assert naming.is_sample("Cinderella.2015.REPACK.1080p.10bit.BluRay.6CH.sample.mkv", 25_000_000)
    assert naming.is_sample("sample-the.emoji.movie.mkv", 100_000_000)
    assert not naming.is_sample("Samplers 2019 1080p.mkv", 100_000_000)  # just a word that starts with "sample"
    assert not naming.is_sample("The Sample 2020 1080p.mkv", 4 * 1024 ** 3)  # a real movie is far bigger than a sample


def test_a_wrong_codec_tag_is_a_note_not_a_problem(lib):
    media = lib["married_children_episode"][0]
    assert media["video"]["codec"] == "hevc"
    n = naming.parse("P:\\Married with Children\\Season 01\\Married.with.Children.S01E01.480p.DVDRip.x264-GRPE.mkv", "P:\\")
    a = analyze(media, n)
    assert "fib-codec" in {f["id"] for f in a["flags"]}
    assert "filename-fib" not in a["attention"]  # harmless, so it doesn't land on "Needs a look"
    both = naming.parse("P:\\Married with Children\\Season 01\\Married.with.Children.S01E01.480p.DVDRip.x264-GRPE [HEVC].mkv", "P:\\")
    assert "fib-codec" not in {f["id"] for f in analyze(media, both)["flags"]}  # the name says both - no fib


def test_episodes_without_numbers_are_flagged(lib):
    media = lib["south_park_episode"][0]
    n = naming.parse("P:\\South Park Season 1 to 26 Mp4 1080p\\Season 24\\X1 South Park Post Covid.mp4", "P:\\")
    assert n["kind"] == "episode" and n["episode"] is None and n["show"] == "South Park"
    a = analyze(media, n)
    assert "no-episode-number" in {f["id"] for f in a["flags"]} and "plex-naming" in a["attention"]
    ok = naming.parse("P:\\South Park Season 1 to 26 Mp4 1080p\\Season 01\\South Park S01E01.mp4", "P:\\")
    assert "plex-naming" not in analyze(media, ok)["attention"]


def test_settings_only_store_changes(tmp_path):
    s = Settings(tmp_path)
    s.save()
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {}
    s.data["sources"].append({"display": "P:\\", "path": "\\\\nas\\share\\", "enabled": True})
    s.data["scan"]["workers"] = 3
    s.save()
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved == {"sources": [{"display": "P:\\", "path": "\\\\nas\\share\\", "enabled": True}], "scan": {"workers": 3}}
    again = Settings(tmp_path)
    assert again["scan"]["workers"] == 3 and again["scan"]["min_size_mb"] == 20  # untouched defaults still apply


def test_old_rows_get_their_names_reparsed(tmp_path, lib):
    media = lib["tmnt1990_h264"][0]
    stale_name = {"kind": "movie", "title": "Joe Dirt", "year": 2001, "claims": {}}
    conn = db.connect(tmp_path / "t.db")
    db.upsert(conn, {"root": "\\\\nas\\share\\", "path": "\\\\nas\\share\\x.mp4", "display_path": JOE_DIRT_2, "size": media["size"],
                     "mtime": 0, "status": "ok", "probe_version": PROBE_VERSION, "analysis_version": ANALYSIS_VERSION - 1,
                     "name": stale_name, "media": media, "analysis": None,
                     "row": make_row(JOE_DIRT_2, media["size"], None, stale_name, None, "ok"), "raw": None, "error": None, "scanned_at": 0})
    settings = Settings(tmp_path)
    settings.data["sources"] = [{"display": "P:\\", "path": "\\\\nas\\share\\", "enabled": True}]
    assert reanalyze(conn, settings) == 1
    row = db.rows(conn)[0]
    assert (row["title"], row["year"]) == ("Joe Dirt 2 Beautiful Loser", 2015)
    assert reanalyze(conn, settings) == 0  # up to date now
