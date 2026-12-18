"""0.3.0 encode options API: the option lists, and live size/time/quality estimates for any choice.

GET  /api/encoders  -> option lists, defaults, whether calibration has run
POST /api/estimate  {file_ids:[...]} or {tag:"shrinkable"}, plus codec/hardware/preset/speed/cap_1080p/audio/subs/profile
                    -> {items:[...], totals:{...}}   (pure math + cached samples: nothing is encoded or read from the NAS)
"""

from __future__ import annotations

import json
from functools import lru_cache

from fastapi import HTTPException

from .. import encoders, tools
from ..analysis.estimate import estimate_for, schedule
from ..jobs import JobError

MAX_FILES = 5000
_FILE_COLS = "id, path, display_path, size, mtime, status, name, media, analysis, row"


def _files(c, ids: list[int] | None, tag: str | None) -> list[dict]:
    if ids is not None:
        ids = [int(i) for i in ids][:MAX_FILES]
        if not ids:
            return []
        q = f"SELECT {_FILE_COLS} FROM files WHERE id IN ({','.join('?' * len(ids))})"
        rows = c.execute(q, ids).fetchall()
    else:
        rows = c.execute(f"SELECT {_FILE_COLS} FROM files WHERE row IS NOT NULL").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for k in ("name", "media", "analysis", "row"):
            d[k] = json.loads(d[k]) if d.get(k) else {}
        if tag is not None and (d["row"].get("status") != "ok" or tag not in (d["row"].get("attention") or [])):
            continue
        out.append(d)
    return out[:MAX_FILES]


def _samples(c, files: list[dict]) -> dict[int, list[dict]]:
    by_id = {f["id"]: f for f in files}
    out: dict[int, list[dict]] = {}
    ids = list(by_id)
    for i in range(0, len(ids), 900):  # SQLite's parameter limit
        chunk = ids[i:i + 900]
        for r in c.execute(f"SELECT * FROM samples WHERE file_id IN ({','.join('?' * len(chunk))}) ORDER BY id DESC", chunk):
            d = dict(r)
            f = by_id[d["file_id"]]
            if d["file_size"] != f.get("size") or abs(d["file_mtime"] - float(f.get("mtime") or 0)) >= 2:
                continue  # the file changed since: stale
            d["detail"] = json.loads(d["detail"]) if d.get("detail") else {}
            out.setdefault(d["file_id"], []).append(d)
    return out


def estimate_batch(c, settings, data_dir, body: dict) -> dict:
    ids, tag = body.get("file_ids"), body.get("tag")
    if ids is None and not tag:
        raise JobError("Send file_ids or a tag.")
    try:
        base = encoders.Options.parse(body)
    except JobError:
        raise
    files = _files(c, ids, tag)
    samples = _samples(c, files)
    factors = encoders.Factors.load(data_dir)
    setups = settings.data.get("setups") or []
    jobs_cfg = settings.data.get("jobs") or {}
    gpu_lanes = jobs_cfg.get("gpu_lanes") or jobs_cfg.get("encode_lanes") or 1
    cpu_lanes = jobs_cfg.get("cpu_lanes") or 1
    hybrid = base.hardware == "hybrid"
    items, cpu_items = [], []
    for f in files:
        o = encoders.options_for(f, body)
        items.append(estimate_for(f, o, factors, samples.get(f["id"]), setups, lane="gpu" if hybrid else None))
        if hybrid:
            cpu_items.append(estimate_for(f, o, factors, samples.get(f["id"]), setups, lane="cpu"))
    ok = [i for i, it in enumerate(items) if not it["problem"]]
    wall, lanes = schedule([items[i] for i in ok], gpu_lanes, cpu_lanes, [cpu_items[i] for i in ok] if hybrid else None)
    if hybrid:  # each file shows the encoder it would actually get
        for i, lane in zip(ok, lanes):
            if lane == "cpu":
                items[i] = cpu_items[i]
    good = [items[i] for i in ok]
    before = sum(int(it.get("size") or 0) for it in good)
    after = sum(int(it.get("est_bytes") or 0) for it in good)
    bases = {it["basis"] for it in good}
    return {
        "options": base.to_dict(),
        "items": items,
        "totals": {"count": len(good), "skipped": len(items) - len(good), "bytes_before": before, "est_bytes": after,
                   "savings": before - after, "est_seconds": sum(it["est_seconds"] or 0 for it in good),
                   "wall_seconds": wall, "gpu_lanes": int(gpu_lanes), "cpu_lanes": int(cpu_lanes),
                   "basis": sorted(bases), "calibrated": factors.calibrated()},
    }


@lru_cache(maxsize=1)
def capabilities():
    """Probe real one-frame encodes. A compiled NVENC encoder alone proves nothing."""
    exe = tools.find_tool("ffmpeg")
    result = {}
    for name in encoders.ENCODERS:
        result[name] = bool(exe and tools._run(
            [exe, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=size=320x240",
             "-frames:v", "1", "-c:v", name, "-f", "null", "-"], 10)[0] == 0)
    return result


def hardware_default(action, params):
    if action in ("shrink", "sample") and (params is None or isinstance(params, dict)):
        opts = params or {}
        if "hardware" not in opts and not capabilities().get(f"{opts.get('codec', 'hevc')}_nvenc"):
            return {**opts, "hardware": "cpu"}
    return params


def register(app, settings, conn, data_dir) -> None:
    """server.create_app calls this once (conn = its per-request DB context manager)."""

    @app.get("/api/encoders")
    def get_encoders():
        f = encoders.Factors.load(data_dir)
        options = encoders.describe()
        available = capabilities()
        if not available["hevc_nvenc"]:
            options["defaults"]["hardware"] = "cpu"
        return {**options, "available": available, "calibrated": f.calibrated(),
                "calibrated_encoders": [e for e in encoders.ENCODERS if f.calibrated(e)],
                "calibration_created": f.data.get("created")}

    @app.post("/api/estimate")
    def post_estimate(body: dict):
        try:
            with conn() as c:
                return estimate_batch(c, settings, data_dir, hardware_default("shrink", body))
        except JobError as e:
            raise HTTPException(e.status, str(e)) from None
