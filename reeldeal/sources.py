"""Find scannable places (local drives, mapped network drives, NAS shares) and resolve paths.

Mapped drive letters like P: only exist in the logged-in user's session, so ReelDeal stores the
real network path (\\\\nas\\Media) and keeps showing you "P:" on screen.
"""

from __future__ import annotations

import os
import re
import shutil
import string
import sys

IS_WIN = sys.platform == "win32"
DRIVE_TYPES = {2: "removable", 3: "local", 4: "network", 5: "optical", 6: "ramdisk"}


def _unc_for_drive(letter: str) -> str | None:
    if not IS_WIN:
        return None
    import ctypes
    from ctypes import wintypes

    buf = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(len(buf))
    try:
        rc = ctypes.WinDLL("mpr").WNetGetConnectionW(f"{letter}:", buf, ctypes.byref(size))
    except OSError:
        return None
    return buf.value if rc == 0 and buf.value else None


def _volume_label(root: str) -> str | None:
    if not IS_WIN:
        return None
    import ctypes

    name = ctypes.create_unicode_buffer(261)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(ctypes.c_wchar_p(root), name, 261, None, None, None, None, 0)
    return (name.value or None) if ok else None


def suggestions() -> list[dict]:
    """Drives and shares worth offering in the 'pick what to scan' list."""
    out = []
    if IS_WIN:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask & (1 << i):
                continue
            root = f"{letter}:\\"
            kind = DRIVE_TYPES.get(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)), "other")
            if kind == "optical":
                continue
            unc = _unc_for_drive(letter) if kind == "network" else None
            entry = {"display": root, "path": (unc.rstrip("\\") + "\\") if unc else root, "kind": kind, "label": None if unc else _volume_label(root)}
            try:
                u = shutil.disk_usage(root)
                entry.update(total=u.total, free=u.free)
            except OSError:
                entry.update(total=None, free=None)
            out.append(entry)
    else:
        seen = set()
        try:
            with open("/proc/mounts", encoding="utf-8") as f:
                for line in f:
                    dev, mnt, fstype = line.split()[:3]
                    if fstype in ("cifs", "smb3", "nfs", "nfs4") or mnt.startswith(("/mnt/", "/media/")):
                        mnt = mnt.replace("\\040", " ")
                        if mnt not in seen:
                            seen.add(mnt)
                            out.append({"display": mnt, "path": mnt, "kind": "network" if fstype in ("cifs", "smb3", "nfs", "nfs4") else "local", "label": dev})
        except OSError:
            pass
        home = os.path.expanduser("~")
        out.append({"display": home, "path": home, "kind": "local", "label": "home"})
    return out


def resolve(path: str) -> dict:
    """User-typed path -> {'display': what they typed (tidied), 'path': canonical path to scan}."""
    p = path.strip().strip('"')
    if IS_WIN:
        p = p.replace("/", "\\")
        m = re.match(r"^([A-Za-z]):(\\.*)?$", p)
        if m:
            letter, rest = m.group(1).upper(), (m.group(2) or "\\")
            display = f"{letter}:{rest}"
            unc = _unc_for_drive(letter)
            if unc:
                return {"display": display, "path": unc.rstrip("\\") + rest}
            return {"display": display, "path": display}
        if p.startswith("\\\\"):
            p = p.rstrip("\\") + "\\"
        elif len(p) > 3:
            p = p.rstrip("\\")
        return {"display": p, "path": p}
    p = os.path.abspath(os.path.expanduser(p))
    return {"display": p, "path": p}


def path_under(path: str, root: str) -> bool:
    """True if `path` is equal to `root` or strictly inside it (respects folder boundaries)."""
    if not root:
        return False
    p = path.replace("/", "\\").lower()
    r = root.replace("/", "\\").rstrip("\\").lower()
    if not r:
        return True
    return p == r or p.startswith(r + "\\")


def to_display(source: dict, path: str) -> str:
    """Map a canonical path back under the source's display root (\\\\nas\\share\\x -> P:\\x)."""
    root, disp = source["path"], source["display"]
    if path_under(path, root):
        rest = path[len(root.rstrip("\\/")):].lstrip("\\/")
        if not rest:
            return disp
        sep = "\\" if "\\" in disp or "\\" in root else "/"
        return disp.rstrip("\\/") + sep + rest
    return path
