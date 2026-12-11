"""Fill a ReelDeal data folder with the real-file test fixtures, for UI work and screenshots.

    python tools/dev/demo_db.py <data-folder>
    REELDEAL_DATA=<data-folder> python -m reeldeal --no-window

Nothing here touches real video files: the fixtures are saved ffprobe output.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from reeldeal import db, naming  # noqa: E402
from reeldeal.analysis import analyze  # noqa: E402
from reeldeal.analysis.devices import EXAMPLE_SETUPS  # noqa: E402
from reeldeal.config import Settings  # noqa: E402
from reeldeal.probe import PROBE_VERSION, normalize  # noqa: E402
from reeldeal.scanner import ANALYSIS_VERSION, make_row  # noqa: E402

UNC = os.environ.get("REELDEAL_LIBRARY_UNC", "\\\\nas\\media\\")


def main(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    settings = Settings(folder)
    settings.data["sources"] = [{"display": "P:\\", "path": UNC, "enabled": True}]
    settings.data["setups"] = EXAMPLE_SETUPS
    settings.save()
    conn = db.connect(folder / "library.db")
    fixtures = ROOT / "tests" / "fixtures"
    now = time.time()
    n = 0
    for meta_path in sorted(fixtures.glob("*.meta.json")):
        key = meta_path.name[: -len(".meta.json")]
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        raw = json.loads((fixtures / f"{key}.json").read_text(encoding="utf-8"))
        fp = fixtures / f"{key}.frame.json"
        frame = json.loads(fp.read_text(encoding="utf-8")) if fp.exists() and fp.stat().st_size else None
        media = normalize(raw, frame, size=meta["size"])
        disp = meta["display_path"]
        name = naming.parse(disp, "P:\\")
        analysis = analyze(media, name, settings["setups"])
        status = "ok" if media["ok"] else "broken"
        db.upsert(conn, {
            "root": UNC, "path": disp, "display_path": disp, "size": meta["size"], "mtime": 0, "status": status,
            "probe_version": PROBE_VERSION, "analysis_version": ANALYSIS_VERSION, "name": name, "media": media,
            "analysis": analysis, "row": make_row(disp, meta["size"], media, name, analysis, status),
            "raw": raw, "error": None, "scanned_at": now,
        })
        n += 1
    disp = "P:\\Super Troopers 2001 1080p\\Super.Troopers.2001.1080p.BluRay.x264.mkv.!qB"
    name = naming.parse(disp, "P:\\")
    db.upsert(conn, {
        "root": UNC, "path": disp, "display_path": disp, "size": 3_221_225_472, "mtime": 0, "status": "incomplete",
        "probe_version": PROBE_VERSION, "analysis_version": ANALYSIS_VERSION, "name": name,
        "row": make_row(disp, 3_221_225_472, None, name, None, "incomplete"), "scanned_at": now,
    })
    sid = db.scan_started(conn, [UNC])
    db.scan_finished(conn, sid, n + 1, n, 0, False)
    conn.close()
    print(f"seeded {n} files + 1 unfinished download into {folder}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "demo-data"))
