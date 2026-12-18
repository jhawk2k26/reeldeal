"""Read-only frame previews and portable reports."""
import base64
import csv
import io
import json
from pathlib import Path

from fastapi import HTTPException, Query, Response

from .. import cleanup, db, probe, scanner, swap, tools
from ..analysis.devices import validate_setups
from ..jobs import JobError


def compare(job, seconds):
    undo = job.get("undo") or {}
    if job["state"] != "done" or job["action"] != "shrink" or not undo:
        raise HTTPException(409, "A completed shrink with its original is required.")
    try:
        paths = [Path(undo["quarantine"]), Path(undo["original"])]
        hashes = [undo["original_fingerprint"]["sha256"], undo["new_sha256"]]
        stats = [swap.snapshot(p) for p in paths]
        frames = []
        for path, digest in zip(paths, hashes):
            if not digest or swap.sha256_file(path) != digest:
                raise JobError("Changed copy")
            raw, error = tools.ffprobe(str(path))
            video, index = probe._pick_main_video((raw or {}).get("streams", []))
            if error or not video:
                raise HTTPException(422, "Cannot identify both main video tracks.")
            rc, data, _ = tools._run([
                tools.find_tool("ffmpeg") or "ffmpeg", "-nostdin", "-v", "error",
                "-protocol_whitelist", "file", "-ss", f"{seconds:.6f}", "-i", tools.long_path(str(path)),
                "-map", f"0:v:{index}", "-frames:v", "1", "-vf", "scale=w=min(1920\\,iw):h=-2",
                "-c:v", "png", "-f", "image2pipe", "-"], 60)
            if rc or not data.startswith(b"\x89PNG"):
                raise HTTPException(422, "Cannot decode both frames. Try an earlier time or check FFmpeg.")
            frames.append(base64.b64encode(data).decode("ascii"))
        for path, stat in zip(paths, stats):
            swap.check_snapshot(path, stat)
        return frames
    except (KeyError, OSError, JobError, TypeError):
        raise HTTPException(409, "One copy is missing, changed or cannot be verified.")


def register(app, conn, settings, sc):
    @app.get("/api/report")
    def report():
        with conn() as c:
            return summarize(c, settings)

    @app.get("/api/report.csv")
    def csv_file():
        return download("report.csv", csv_report(report()), "text/csv")

    @app.get("/api/report.pdf")
    def pdf_file():
        return download("report.pdf", pdf_report(report()), "application/pdf")

    @app.get("/api/preferences")
    def backup():
        payload = {"version": 1, "setups": validate_setups(settings["setups"]),
                   "scan": {k: settings["scan"][k] for k in LIMITS}}
        return download("preferences.json", json.dumps(payload, indent=2), "application/json")

    @app.put("/api/preferences")
    def restore(body: dict):
        try:
            if set(body) != {"version", "setups", "scan"} or type(body["version"]) != int or body["version"] != 1:
                raise ValueError
            scan = body["scan"]
            if not isinstance(scan, dict) or set(scan) != set(LIMITS) or any(
                    type(scan[k]) != int or not lo <= scan[k] <= hi for k, (lo, hi) in LIMITS.items()):
                raise ValueError
            setups = validate_setups(body["setups"])
            if json.dumps(setups, sort_keys=True) != json.dumps(body["setups"], sort_keys=True):
                raise ValueError
        except (AttributeError, ValueError, TypeError):
            raise HTTPException(400, "Invalid TV or scan preferences. Choose a ReelDeal backup.")
        if sc.snapshot()["running"]:
            raise HTTPException(409, "Wait for the scan to finish.")
        with settings._lock:
            old = settings.data
            settings.data = {**old, "setups": setups, "scan": {**old["scan"], **scan}}
            try:
                settings.save()
            except OSError:
                settings.data = old
                raise HTTPException(500, "Cannot save preferences. Check disk space.")
        with conn() as c:
            scanner.reanalyze(c, settings, only_stale=False)
        return {"restored": True}

    @app.get("/api/jobs/{jid}/frames")
    def frames(jid: int, response: Response, seconds: float = Query(ge=0, le=1_000_000)):
        response.headers["Cache-Control"] = "no-store"
        with conn() as c:
            job = db.job_get(c, jid)
        if not job:
            raise HTTPException(404, "Unknown job.")
        return compare(job, seconds)

def summarize(c, settings):
    """Only recorded purges earn credit. Offline/missing files never imply savings."""
    held = cleanup.list_quarantine(c, settings)
    report = dict(quarantine_bytes=held["total"],
                  undone_bytes=sum(i["size"] for i in held["items"] if i["undone_copy"]),
                  reclaimed_bytes=0, pending_bytes=0, rows=[], hardware=[])
    duplicate_bytes = c.execute("SELECT COALESCE(SUM(bytes),0) FROM duplicate_purges").fetchone()[0]
    if duplicate_bytes:
        report["reclaimed_bytes"] = duplicate_bytes
        report["rows"].append(dict(job="all", action="duplicate", status="purged", lane="-",
                                   estimated_s=None, actual_s=None, realtime=None,
                                   reclaimed_bytes=duplicate_bytes, pending_bytes=0))
    hardware = {}
    for record in c.execute("SELECT * FROM jobs WHERE state IN ('done','undone') ORDER BY id"):
        j = db._job(record)
        r, undo = j["result"] or {}, j["undo"] or {}
        action = j["action"]
        if action not in ("shrink", "free-fix", "add-dd", "sample", "test-clip"):
            continue
        actual = j["active_seconds"]
        if actual is None and j["started"] and j["finished"] and not r.get("note"):
            actual = max(0, j["finished"] - j["started"])
        encoder = j["lane"] if j["lane"] in ("cpu", "gpu", "remux") else "unknown"
        before = r.get("size_before", (undo.get("original_fingerprint") or {}).get("size"))
        after = r.get("size_after", undo.get("new_size"))
        status, saved, pending, speed = j["state"], 0, 0, None
        if status == "done" and action in swap.SWAP_ACTIONS:
            if before is None or after is None:
                status = "unknown"
            elif r.get("original_deleted"):
                status, saved = "purged", before - after
            elif undo:
                status, pending = "held", before - after
            else:
                status = "unknown"
        if action == "shrink" and actual and r.get("duration"):
            speed = round(r["duration"] / actual, 3)
            totals = hardware.setdefault(encoder, [0, 0, 0])
            totals[0] += 1
            totals[1] += r["duration"]
            totals[2] += actual
        report["rows"].append(dict(job=j["id"], action=action, status=status, lane=encoder,
                                   estimated_s=j["estimated_seconds"], actual_s=round(actual, 3) if actual is not None else None,
                                   realtime=speed, reclaimed_bytes=saved, pending_bytes=pending))
        report["reclaimed_bytes"] += saved
        report["pending_bytes"] += pending
    for lane, (count, duration, elapsed) in hardware.items():
        report["hardware"].append(dict(encoder=lane, jobs=count, speed=round(duration / elapsed, 3)))
    return report


LIMITS = {"workers": (1, 64), "min_size_mb": (0, 1_000_000),
          "probe_timeout_sec": (1, 3600), "frame_timeout_sec": (1, 3600)}


def download(name, body, mime):
    return Response(body, media_type=mime, headers={"Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="ReelDeal-{name}"'})


def csv_report(report):
    out = io.StringIO(newline="")
    fields = "job action status lane estimated_s actual_s realtime reclaimed_bytes pending_bytes".split()
    writer = csv.DictWriter(out, fields + ["quarantine_bytes", "undone_bytes"])
    writer.writeheader()
    writer.writerows(report["rows"])
    writer.writerow({"job": "TOTAL", **{k: v for k, v in report.items() if k.endswith("_bytes")}})
    return out.getvalue()


def pdf_report(r):
    """Small paginated PDF using only fixed ASCII labels and numeric report values."""
    rows = [[str(v) if v is not None else "-" for v in row.values()] for row in r["rows"]]
    headings = ["Job", "Action", "State", "Lane", "Est s", "Actual s", "Speed x", "Reclaimed B", "Pending B"]
    widths = [max(map(len, col)) for col in zip(headings, *rows)]

    def line(values):
        return "  ".join(v.ljust(w) for v, w in zip(values, widths))

    pages = max(1, (len(rows) + 30) // 31)
    kids = " ".join(f"{4+i*2} 0 R" for i in range(pages))
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"]
    for i in range(pages):
        lines = [f"ReelDeal    /    Space and performance                                     {i+1} of {pages}",
                 "", f"Reclaimed after purge: {r['reclaimed_bytes']:,} bytes    Pending: {r['pending_bytes']:,} bytes",
                 f"Visible quarantine: {r['quarantine_bytes']:,} bytes    Includes undone copies: {r['undone_bytes']:,} bytes",
                 "Pending excludes undone jobs. Offline folders may be missing. Speed includes verification.",
                 "", line(headings), "-" * len(line(headings))]
        lines.extend(map(line, rows[i*31:i*31+31]))
        size = min(10, 1180 / len(line(headings)))
        stream = f"BT /F {size:.2f} Tf 36 570 Td 13 TL\n"
        stream += "".join(f"({s}) Tj T*\n" for s in lines) + "ET\n"
        objects.extend([f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 792 612] /Contents {5+2*i} 0 R "
                        "/Resources << /Font << /F 3 0 R >> >> >>",
                        f"<< /Length {len(stream)} >>\nstream\n{stream}endstream"])
    out = io.BytesIO(b"")
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{obj}\nendobj\n".encode("ascii"))
    start = out.tell()
    out.write(f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return out.getvalue()
