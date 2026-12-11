"""One-off: find library files whose later parts are all zero bytes (a half-finished copy/download).

Reads 64 KB at 25/50/75/90/99% of every file in the library DB. Read-only.
"""
import os, sqlite3, sys

DB = os.path.expandvars(r"%LOCALAPPDATA%\ReelDeal\library.db")
POINTS = (0.25, 0.50, 0.75, 0.90, 0.99)
BLOCK = 65536

c = sqlite3.connect(DB)
rows = c.execute("select id, path, size from files order by size desc").fetchall()
bad = []
for i, (fid, path, size) in enumerate(rows):
    try:
        with open(path, "rb") as f:
            zero = []
            for p in POINTS:
                f.seek(int(size * p))
                b = f.read(BLOCK)
                if b and not b.strip(b"\0"):
                    zero.append(p)
    except OSError as e:
        print(f"ERR {fid} {path}: {e}", flush=True)
        continue
    if zero:
        bad.append((fid, path, size, zero))
        print(f"ZERO {fid} {size/1e9:.1f} GB at {zero}: {path}", flush=True)
    if i % 100 == 0:
        print(f"... {i}/{len(rows)}", flush=True)
print(f"done: {len(bad)} of {len(rows)} files have all-zero blocks")
