"""Dev helper: have a local Ollama model draft tooltip text for the glossary.

Runs on any machine that can reach an Ollama endpoint (ideally through a logging proxy, so usage gets
logged). Output is a DRAFT: every entry gets fact-checked and edited by hand before shipping.
Usage: python3 draft_glossary.py http://localhost:11434 qwen3-vl:8b-instruct out.json
"""

import json
import sys
import time
import urllib.request

TERMS = {
    "codec": ("Codec", "software format that compresses video or audio"),
    "container": ("Container (MKV / MP4)", "the file wrapper holding video, audio and subtitle tracks"),
    "hevc": ("HEVC (H.265)", "modern video codec, ~half the size of H.264 at equal quality"),
    "h264": ("H.264 (AVC)", "older, universally supported video codec"),
    "av1": ("AV1", "newest royalty-free codec, smallest files, patchy device support"),
    "vp9": ("VP9", "Google's codec used by YouTube"),
    "mpeg2": ("MPEG-2", "DVD-era codec, very inefficient"),
    "bitrate": ("Bitrate", "how many megabits per second the file uses; size = bitrate x duration"),
    "resolution": ("Resolution (4K / 1080p)", "pixel dimensions of the picture"),
    "frame-rate": ("Frame rate (fps)", "frames per second; films are 23.976"),
    "bit-depth": ("Bit depth (8-bit / 10-bit)", "shades per color channel; 10-bit avoids banding"),
    "chroma": ("Chroma subsampling (4:2:0)", "color stored at lower resolution than brightness"),
    "interlaced": ("Interlaced video", "old TV method of drawing alternate lines; causes comb artifacts"),
    "sdr": ("SDR", "standard dynamic range, normal brightness range"),
    "hdr": ("HDR", "high dynamic range: brighter highlights, deeper shadows, wider colors"),
    "hdr10": ("HDR10", "the baseline HDR format with fixed brightness info for the whole movie"),
    "hdr10plus": ("HDR10+", "Samsung-backed HDR with scene-by-scene brightness info"),
    "dolby-vision": ("Dolby Vision", "Dolby's HDR with scene-by-scene info; needs TV and streamer support"),
    "dv-profile-5": ("Dolby Vision Profile 5", "streaming DV with NO HDR10 fallback layer; wrong colors without DV support"),
    "dv-profile-7": ("Dolby Vision Profile 7", "UHD Blu-ray DV: HDR10 base + enhancement layer; Rokus can't do it"),
    "dv-profile-8": ("Dolby Vision Profile 8", "DV on top of a normal HDR10 picture; falls back to HDR10"),
    "fake-hdr": ("8-bit \"HDR\"", "video flagged HDR but only 8-bit without HDR metadata, usually converted from SDR"),
    "hlg": ("HLG", "broadcast HDR format"),
    "color-range": ("Color range (limited / full)", "which number range means black and white"),
    "mastering-display": ("Mastering display info", "HDR10 metadata describing the studio monitor brightness"),
    "maxcll": ("MaxCLL / MaxFALL", "brightest pixel and brightest average frame in nits"),
    "upscaled": ("AI upscale", "software-enlarged video; extra detail is invented"),
    "audio-channels": ("Channels (stereo / 5.1 / 7.1)", "number of speakers the audio is mixed for"),
    "dolby-digital": ("Dolby Digital (AC-3)", "classic surround format every TV and Roku handles"),
    "dolby-digital-plus": ("Dolby Digital Plus (E-AC-3)", "streaming surround format, can carry Atmos"),
    "truehd": ("Dolby TrueHD", "lossless Blu-ray audio; Rokus can't play it"),
    "atmos": ("Dolby Atmos", "3D audio with height channels; needs an Atmos soundbar or receiver"),
    "dts": ("DTS", "surround format; many TVs (all Samsungs) can't decode it"),
    "dts-hd-ma": ("DTS-HD Master Audio", "lossless DTS from Blu-ray; Rokus only send its lossy core"),
    "aac": ("AAC", "common audio codec; Plex converts 5.1 AAC for Rokus"),
    "lossless": ("Lossless audio", "bit-perfect studio audio (TrueHD, DTS-HD MA, FLAC); large"),
    "default-track": ("Default track", "the audio/subtitle track a player picks automatically"),
    "subtitles": ("Subtitles", "text or picture tracks with dialogue"),
    "pgs": ("PGS subtitles", "picture-based Blu-ray subtitles; may force Plex to burn them in"),
    "srt": ("SRT subtitles", "plain text subtitles every player handles"),
    "forced-subs": ("Forced subtitles", "only shown for foreign-language lines"),
    "direct-play": ("Direct play", "Plex sends the file untouched; best quality, no server work"),
    "transcode": ("Transcode", "Plex converts the file on the fly; costs quality and CPU/GPU"),
    "direct-stream": ("Direct stream", "Plex repackages or converts only the audio, video untouched"),
    "remux": ("Remux", "rebuilding a file with the same streams, no quality loss; also a disc copy"),
    "re-encode": ("Re-encode", "compressing the video again; smaller but always loses a little"),
    "generation-loss": ("Generation loss", "quality lost each time a lossy file is re-compressed"),
    "vmaf": ("VMAF", "Netflix's 0-100 score of how close an encode looks to the original"),
    "nvenc": ("NVENC", "the dedicated video encoder chip in NVIDIA GPUs"),
    "crf": ("CRF / CQ (quality level)", "encode setting that targets a quality instead of a size"),
    "roku": ("Roku", "the streaming stick/box that actually plays the file"),
    "wifi-buffering": ("Buffering over Wi-Fi", "high-bitrate files can outrun the wireless link"),
    "ballpark": ("Ballpark estimate", "math-only guess, about plus or minus a third"),
    "broken-file": ("Broken file", "can't be read as video; re-download it"),
    "incomplete-download": ("Unfinished download", "file still downloading (.!qB / .part)"),
    "duplicate": ("Duplicate", "the same movie stored more than once"),
    "free-fix": ("Free fix", "a change that needs no re-encode, e.g. switching the default track"),
    "nerd-stats": ("Nerd stats", "the raw technical readout from ffprobe"),
}

SYSTEM = (
    "You write tooltip text for a desktop app that explains video files to non-technical people. "
    "The reader watches Plex on two 4K TVs through Roku streamers: a Roku Express 4K on a Samsung TV "
    "(no Dolby Vision, no DTS) and a Roku Streaming Stick 4K on a 2021 Vizio (has Dolby Vision). Sound "
    "comes from TV speakers. Be accurate; never invent numbers. Plain, friendly, short sentences."
)


def ask(base: str, model: str, batch: dict) -> dict:
    listing = "\n".join(f'- key "{k}": {name} (meaning: {hint})' for k, (name, hint) in batch.items())
    prompt = (
        "For each term below, return a JSON object keyed by the given key. Each value must be an object with:\n"
        '  "term": display name (as given),\n'
        '  "plain": 1-2 short sentences a non-techie understands,\n'
        '  "why": 1 sentence on why it matters for THIS reader\'s Plex/Roku/TV setup,\n'
        '  "nerd": 1-2 sentences of technical detail.\n'
        "Return ONLY the JSON object.\n\nTerms:\n" + listing
    )
    body = json.dumps({
        "model": model, "stream": False, "format": "json",
        "options": {"temperature": 0.2, "num_ctx": 8192},
        "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(f"{base}/api/chat", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        reply = json.loads(r.read())
    return json.loads(reply["message"]["content"])


def main() -> None:
    base, model, out = sys.argv[1], sys.argv[2], sys.argv[3]
    keys = list(TERMS)
    result = {}
    for i in range(0, len(keys), 8):
        batch = {k: TERMS[k] for k in keys[i:i + 8]}
        t0 = time.time()
        try:
            got = ask(base, model, batch)
        except Exception as e:  # keep going; missing entries get written by hand
            print(f"batch {i // 8 + 1}: FAILED {e}", flush=True)
            continue
        result.update({k: v for k, v in got.items() if k in batch})
        print(f"batch {i // 8 + 1}: {len(got)} entries in {time.time() - t0:.0f}s", flush=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1, ensure_ascii=False)
    print(f"wrote {len(result)}/{len(TERMS)} entries to {out}")


if __name__ == "__main__":
    main()
