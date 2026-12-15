"""Encoders, quality presets and encode options (0.3.0: GPU / CPU / hybrid, HEVC or AV1).

Four encoders, all in the bundled FFmpeg 9.1:
  hevc_nvenc  NVIDIA HEVC   (GPU)  fast, the 0.2.0 default
  av1_nvenc   NVIDIA AV1    (GPU)  RTX 40/50 only; smaller files, fewer players can play it
  libx265     x265 HEVC     (CPU)  smaller than NVENC at the same quality, much slower
  libsvtav1   SVT-AV1       (CPU)  smallest, slowest
Hybrid = a GPU lane and a CPU lane working on DIFFERENT files at once. Never one file split across
both: chunks from two encoders show visible seams.

Every number that says how big or how slow an encoder is starts as a guess (DEFAULTS below) and is
replaced by the calibration sweep (reeldeal.calibrate -> calibration.json in the data folder). The UI
says which one it's showing.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path

CODECS = ("hevc", "av1")
HARDWARE = ("gpu", "cpu", "hybrid")
SPEEDS = ("fast", "balanced", "slow")
AUDIO_MODES = ("all", "main_dd")
SUB_MODES = ("keep", "strip")
PROFILES = ("plex", "footage")

PRESETS = {  # VMAF mean the sample search must reach; the 5th-percentile frame must reach target - 3
    "archive": {"label": "Archive", "target": 97.0},
    "excellent": {"label": "Excellent", "target": 95.0},
    "great": {"label": "Great", "target": 93.0},
    "good": {"label": "Good", "target": 90.0},
    "compact": {"label": "Compact", "target": 87.0},
}
PRESET_ORDER = tuple(PRESETS)

ENCODER_FOR = {("hevc", "gpu"): "hevc_nvenc", ("av1", "gpu"): "av1_nvenc",
               ("hevc", "cpu"): "libx265", ("av1", "cpu"): "libsvtav1"}


@dataclass(frozen=True)
class Encoder:
    id: str
    codec: str
    lane: str                     # gpu | cpu
    label: str
    q_name: str                   # the ffmpeg quality option: cq or crf
    q_max: int
    speeds: dict                  # speed -> extra args
    pix_fmt_10: str
    pix_fmt_8: str


ENCODERS: dict[str, Encoder] = {
    "hevc_nvenc": Encoder("hevc_nvenc", "hevc", "gpu", "NVIDIA HEVC (GPU)", "cq", 51, {
        "fast": ["-preset", "p5"], "balanced": ["-preset", "p7"], "slow": ["-preset", "p7", "-multipass", "fullres"],
    }, "p010le", "yuv420p"),
    "av1_nvenc": Encoder("av1_nvenc", "av1", "gpu", "NVIDIA AV1 (GPU)", "cq", 63, {
        "fast": ["-preset", "p5"], "balanced": ["-preset", "p7"], "slow": ["-preset", "p7", "-multipass", "fullres"],
    }, "p010le", "yuv420p"),
    "libx265": Encoder("libx265", "hevc", "cpu", "x265 HEVC (CPU)", "crf", 51, {
        "fast": ["-preset", "fast"], "balanced": ["-preset", "medium"], "slow": ["-preset", "slow"],
    }, "yuv420p10le", "yuv420p"),
    "libsvtav1": Encoder("libsvtav1", "av1", "cpu", "SVT-AV1 (CPU)", "crf", 63, {
        "fast": ["-preset", "8"], "balanced": ["-preset", "6"], "slow": ["-preset", "4"],
    }, "yuv420p10le", "yuv420p"),
}

# -maxrate/-bufsize matter: with only "-b:v 0", NVENC in FFmpeg 9.1 quietly caps VBR at ~20 Mbps for 4K,
# so every CQ below ~26 came out the same size (found on the first real Pulp Fiction sample).
_NVENC_COMMON = ["-tune", "hq", "-rc", "vbr", "-b:v", "0", "-maxrate", "250M", "-bufsize", "500M",
                 "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "32", "-bf", "4", "-b_ref_mode", "middle"]

# Guesses until calibration. size: output bits relative to hevc_nvenc (balanced) at the same VMAF.
# speed: x realtime for (4K, HD) at balanced. q: the quality value each preset starts its search at.
DEFAULTS = {
    "hevc_nvenc": {"size": 1.00, "speed": {"4K": 2.5, "HD": 6.0}, "q": {"archive": 18, "excellent": 22, "great": 25, "good": 28, "compact": 31}},
    "av1_nvenc": {"size": 0.82, "speed": {"4K": 2.2, "HD": 5.5}, "q": {"archive": 24, "excellent": 30, "great": 34, "good": 38, "compact": 42}},
    "libx265": {"size": 0.88, "speed": {"4K": 0.5, "HD": 1.8}, "q": {"archive": 17, "excellent": 20, "great": 23, "good": 26, "compact": 28}},
    "libsvtav1": {"size": 0.72, "speed": {"4K": 0.4, "HD": 1.5}, "q": {"archive": 22, "excellent": 28, "great": 32, "good": 37, "compact": 42}},
}
# Video bits at each preset relative to Excellent (hevc_nvenc), for the ballpark before any calibration.
PRESET_SCALE = {"archive": 1.5, "excellent": 1.0, "great": 0.78, "good": 0.6, "compact": 0.48}
SPEED_SIZE = {"fast": 1.08, "balanced": 1.0, "slow": 0.96}   # bits vs balanced
SPEED_TIME = {"fast": 1.6, "balanced": 1.0, "slow": 0.55}    # x realtime vs balanced
CAP_SCALE = 0.30  # 4K -> 1080p: about 30% of the 4K bits at the same VMAF (1080p model); calibration doesn't cover it


@dataclass
class Options:
    """One encode's choices. The same dict travels in job params, /api/estimate and /api/encoders defaults."""
    codec: str = "hevc"
    hardware: str = "gpu"
    preset: str = "excellent"
    speed: str = "balanced"
    cap_1080p: bool = False
    audio: str = "all"
    subs: str = "keep"
    profile: str = "plex"

    @classmethod
    def parse(cls, params: dict | None) -> "Options":
        from .jobs import JobError
        p = params or {}
        o = cls()
        for name, allowed in (("codec", CODECS), ("hardware", HARDWARE), ("preset", PRESET_ORDER), ("speed", SPEEDS),
                              ("audio", AUDIO_MODES), ("subs", SUB_MODES), ("profile", PROFILES)):
            val = p.get(name)
            if val is None or val == "":
                continue
            val = str(val).lower()
            if val not in allowed:
                raise JobError(f"Unknown {name} '{val}'. Pick one of: {', '.join(allowed)}.")
            setattr(o, name, val)
        o.cap_1080p = _truthy(p.get("cap_1080p"))
        return o

    def to_dict(self) -> dict:
        return asdict(self)

    def lanes(self) -> tuple[str, ...]:
        return ("gpu", "cpu") if self.hardware == "hybrid" else (self.hardware,)

    def encoder(self, lane: str | None = None) -> Encoder:
        """The encoder for this job; hybrid needs to know which lane it got (defaults to the GPU)."""
        hw = self.hardware if self.hardware != "hybrid" else (kind if (kind := (lane or "").rsplit(":", 1)[-1]) in ("gpu", "cpu") else "gpu")
        return ENCODERS[ENCODER_FOR[(self.codec, hw)]]


def options_for(file: dict | None, params: dict | None) -> Options:
    """Options for one file: a file under a footage (drone) source is footage unless params name a profile."""
    p = dict(params or {})
    f = file or {}
    kind = (f.get("row") or {}).get("kind") or (f.get("name") or {}).get("kind")
    if kind == "footage" and not p.get("profile"):
        p["profile"] = "footage"
    return Options.parse(p)


def _truthy(v) -> bool:
    return v is True or (isinstance(v, (int, float)) and v != 0) or str(v).lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- calibration (factors)
CAL_FILE = "calibration.json"


@dataclass
class Factors:
    """Size/speed/start-q numbers, from calibration.json where it measured them, else DEFAULTS."""
    data: dict = field(default_factory=dict)

    @classmethod
    def load(cls, folder: Path | None) -> "Factors":
        if folder is None:
            return cls()
        try:
            return cls(json.loads((Path(folder) / CAL_FILE).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return cls()

    def calibrated(self, enc: str | None = None) -> bool:
        encs = self.data.get("encoders") or {}
        return bool(encs.get(enc)) if enc else bool(encs)

    def _enc(self, enc: str) -> dict:
        return (self.data.get("encoders") or {}).get(enc) or {}

    def size(self, enc: str) -> float:
        return float(self._enc(enc).get("size") or DEFAULTS[enc]["size"])

    def speed(self, enc: str, bucket: str) -> float:
        return float((self._enc(enc).get("speed") or {}).get(bucket) or DEFAULTS[enc]["speed"][bucket])

    def start_q(self, enc: str, preset: str) -> float:
        """Whole numbers only: SVT-AV1's -crf is an integer option."""
        cal = self._enc(enc).get("q") or {}
        if preset in cal:
            q = float(cal[preset])
        else:  # not measured: step from the nearest calibrated neighbour by the default spacing, so presets stay in order
            order = list(PRESET_ORDER)
            i = order.index(preset)
            near = sorted((abs(order.index(p) - i), p) for p in cal if p in order)
            q = (float(cal[near[0][1]]) + DEFAULTS[enc]["q"][preset] - DEFAULTS[enc]["q"][near[0][1]]) if near \
                else float(DEFAULTS[enc]["q"][preset])
        return float(max(1, min(ENCODERS[enc].q_max, round(q))))

    def preset_scale(self, preset: str) -> float:
        cal = self.data.get("preset_scale") or {}
        if preset in cal:
            return float(cal[preset])
        order = list(PRESET_ORDER)
        i = order.index(preset)
        near = sorted((abs(order.index(p) - i), p) for p in cal if p in order)
        if near:  # scale the nearest measured preset by the default ratio between the two
            p = near[0][1]
            return float(cal[p]) * PRESET_SCALE[preset] / PRESET_SCALE[p]
        return PRESET_SCALE[preset]


def bucket(video: dict | None) -> str:
    return "4K" if ((video or {}).get("width") or 0) > 2000 else "HD"


# ---------------------------------------------------------------- ffmpeg arguments
HDR10_COLOR = ["-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-color_range", "tv"]
SDR_COLOR = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]
_BAD_TAG = (None, "", "unknown", "reserved", "unspecified")


def color_args(video: dict | None, hdr10: bool) -> list[str]:
    """HDR10 gets the fixed BT.2020/PQ tags. Anything else keeps the source's own tags (an SD DVD rip is BT.601,
    drone HLG is arib-std-b67); BT.709 is written only when the source has no tags at all."""
    if hdr10:
        return list(HDR10_COLOR)
    v = video or {}
    tags = {"color_primaries": v.get("color_primaries"), "color_trc": v.get("color_transfer"),
            "colorspace": v.get("color_space")}
    if all(t in _BAD_TAG for t in tags.values()):
        return list(SDR_COLOR)
    if tags["colorspace"] in ("gbr", "rgb"):
        tags["colorspace"] = None  # a mis-tagged YUV file (seen on South Park rips): ffmpeg refuses gbr for YUV output
    if all(t in _BAD_TAG for t in tags.values()):
        return list(SDR_COLOR)
    out = []
    for k, val in tags.items():
        if val not in _BAD_TAG:
            out += [f"-{k}", val]
    return out + ["-color_range", v.get("color_range") or "tv"]


def ten_bit_source(video: dict | None) -> bool:
    pf = str((video or {}).get("pix_fmt") or "")
    return "10" in pf or "12" in pf or (video or {}).get("bit_depth") in (10, 12)


def video_args(enc: Encoder, q: float, opts: Options, video: dict | None, hdr10: bool) -> list[str]:
    """Encoder args for the main picture only: no -map, no :v:N suffix (actions/chunked add those)."""
    ten = True if opts.profile != "footage" else ten_bit_source(video)
    pix = enc.pix_fmt_10 if ten else enc.pix_fmt_8
    args = ["-c:v", enc.id, *enc.speeds[opts.speed]]
    if enc.id in ("hevc_nvenc", "av1_nvenc"):
        args += _NVENC_COMMON
        if enc.id == "hevc_nvenc":
            args += ["-profile:v", "main10" if ten else "main"]
    elif enc.id == "libx265":
        xp = ["log-level=error"]
        if hdr10:  # FFmpeg hands the source's mastering-display/light-level data to x265; hdr10=1 makes it write them
            xp += ["hdr10=1", "hdr10-opt=1", "repeat-headers=1"]
        args += ["-x265-params", ":".join(xp)]
        if ten:
            args += ["-profile:v", "main10"]
    elif enc.id == "libsvtav1":
        # Every keyframe 10 s max so a chunked resume always has a clean cut; film grain left alone (tune 0 = VQ)
        args += ["-g", "240", "-svtav1-params", "tune=0:enable-overlays=1:scd=1"]
    args += [f"-{enc.q_name}", f"{q:g}", "-pix_fmt", pix, *color_args(video, hdr10)]
    return args


def needs_cap(video: dict | None, opts: Options) -> bool:
    v = video or {}
    return opts.cap_1080p and ((v.get("width") or 0) > 1920 or (v.get("height") or 0) > 1080)


def video_filter(video: dict | None, opts: Options) -> str | None:
    """4K -> 1080p (width capped at 1920, height follows, kept even). None when nothing to do."""
    if not needs_cap(video, opts):
        return None
    return "scale=w=1920:h=-2:flags=lanczos"


def next_q(enc: Encoder, tried: dict[float, bool], start: float, step: float = 2, max_tries: int = 3) -> float | None:
    """Target search over the encoder's quality scale (higher q = smaller file, lower quality, for all four):
    go up while it passes, down while it fails, stop once bracketed."""
    if not tried:
        return start
    if len(tried) >= max_tries:
        return None
    ok = [q for q, p in tried.items() if p]
    bad = [q for q, p in tried.items() if not p]
    if ok and bad and min(bad) - max(ok) <= step:
        return None
    if ok and not bad:
        nxt = max(ok) + step
        return None if nxt > enc.q_max or nxt in tried else nxt
    if bad and not ok:
        nxt = max(0.0 if enc.q_name == "cq" else 1.0, min(bad) - step)
        return None if nxt in tried else nxt
    return None


def q_step(enc: Encoder) -> float:
    return 3 if enc.q_max > 51 else 2  # AV1's 0-63 scale is coarser per step


# ---------------------------------------------------------------- lanes (the hook jobs.py calls)
ENCODE_ACTIONS = ("sample", "shrink")


def lane_for(job: dict):
    """jobs.py asks this which lane a job may run in; a tuple = any of them, first free wins."""
    if job.get("action") not in ENCODE_ACTIONS:
        return None  # let jobs.py use its own table
    try:
        lanes = Options.parse(job.get("params")).lanes()
    except Exception:
        lanes = ("gpu",)
    return lanes[0] if len(lanes) == 1 else lanes


# ---------------------------------------------------------------- AV1 playback check
def codec_problems(codec: str, setups: list[dict], players: dict | None = None) -> list[dict]:
    """For AV1: which TVs can't play it (Plex would convert the picture) or aren't confirmed. HEVC is assumed fine
    (every supported player does HEVC). -> [{"setup": name, "level": "bad"|"test", "text": ...}]"""
    if codec != "av1":
        return []
    from .analysis.devices import PLAYERS
    players = players or PLAYERS
    out = []
    for s in setups or []:
        p = players.get(s.get("player"), {})
        ok = p.get("av1")
        if ok is False:
            out.append({"setup": s.get("name"), "level": "bad",
                        "text": f"AV1 won't play on {s.get('name')} ({p.get('label', 'its player')}): Plex would convert every one."})
        elif ok is not True:
            out.append({"setup": s.get("name"), "level": "test",
                        "text": f"AV1 on {s.get('name')} isn't confirmed. Make a test clip first."})
    return out


def describe() -> dict:
    """The option lists for the UI (GET /api/encoders)."""
    return {
        "codecs": [{"id": "hevc", "label": "HEVC (plays almost everywhere)"}, {"id": "av1", "label": "AV1 (smaller, newer players only)"}],
        "hardware": [{"id": "gpu", "label": "GPU (fast)"}, {"id": "cpu", "label": "CPU (smaller, slow)"},
                     {"id": "hybrid", "label": "Hybrid (GPU and CPU on different files at once)"}],
        "presets": [{"id": k, "label": v["label"], "target_vmaf": v["target"]} for k, v in PRESETS.items()],
        "speeds": list(SPEEDS), "audio": list(AUDIO_MODES), "subs": list(SUB_MODES),
        "encoders": [{"id": e.id, "label": e.label, "codec": e.codec, "lane": e.lane} for e in ENCODERS.values()],
        "defaults": Options().to_dict(),
    }


def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None
