"""4.1 Power: GPU power-limit profiles for NVENC encodes, and gentler CPU encodes.

GPU: while GPU-lane jobs run, ReelDeal can lower (or raise) the card's power limit with `nvidia-smi -pl`.
Watts come from the card itself (default / min / max limits), never hardcoded. Setting a limit needs admin:
on Windows one elevated helper (one UAC prompt per change); on Linux `sudo -n` only (a sudoers rule), else
"not permitted". The app itself never runs elevated.
Whatever limit was in place before ReelDeal changed it comes back when the queue goes idle, when the app
exits, and (after a crash) on the next start, from power-restore.json in the data folder. If someone changed
the limit outside ReelDeal meanwhile, theirs wins and nothing is restored. Only GPU index 0 is handled.

CPU: libx265/SVT-AV1 encodes (cpu lane) run at below-normal priority, and on hybrid Intel CPUs on the
P-cores only, when the OS says which cores those are.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

IS_WIN = sys.platform == "win32"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RESTORE_FILE = "power-restore.json"
IDLE_GRACE_SEC = 20  # queue idle this long before restoring: back-to-back jobs don't mean a UAC prompt each
TOLERANCE_W = 1.0

# key, label, what it means, share of the card's default limit (None: special)
PROFILES = (
    ("off", "Don't touch", "Leave the card's power limit alone (ReelDeal never changes it).", None),
    ("quiet", "Quiet", "Cooler and quieter; encodes run a bit slower.", 0.70),
    ("balanced", "Balanced", "Most of the speed for less heat and power.", 0.85),
    ("stock", "Stock", "The card's factory default limit.", 1.0),
    ("max", "Max", "The highest limit the card allows.", None),
)
PROFILE_KEYS = tuple(p[0] for p in PROFILES)
DEFAULT_PROFILE = "off"
QUERY = ["--query-gpu=index,name,power.limit,power.default_limit,power.min_limit,power.max_limit",
         "--format=csv,noheader,nounits"]


def _num(s: str) -> float | None:
    try:
        return float(s.strip())
    except (ValueError, AttributeError):
        return None  # "[N/A]", "[Not Supported]"


def _run(args: list[str], timeout: float = 15) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def parse_query(out: str) -> dict | None:
    """nvidia-smi CSV -> GPU 0's numbers (plus how many GPUs there are). None when there's no usable GPU."""
    rows = [[c.strip() for c in ln.split(",")] for ln in out.splitlines() if ln.count(",") >= 5]
    if not rows:
        return None
    r = rows[0]
    gpu = {"index": int(_num(r[0]) or 0), "name": ",".join(r[1:-4]).strip(), "limit": _num(r[-4]),
           "default": _num(r[-3]), "min": _num(r[-2]), "max": _num(r[-1]), "count": len(rows)}
    return gpu if gpu["limit"] and gpu["default"] else None


def query(run=_run) -> dict | None:
    rc, out = run(["nvidia-smi", *QUERY])
    return parse_query(out) if rc == 0 else None


def profile_watts(gpu: dict | None) -> dict[str, int | None]:
    """Each profile's limit in whole watts for this card, inside [min, max]. "off" is None (don't touch)."""
    out: dict[str, int | None] = {k: None for k in PROFILE_KEYS}
    if not gpu or not gpu.get("default"):
        return out
    lo = gpu.get("min") or 0.0
    hi = gpu.get("max") or gpu["default"]
    for key, _label, _desc, share in PROFILES:
        if key == "off":
            continue
        w = hi if key == "max" else gpu["default"] * share
        out[key] = int(round(min(max(w, lo), hi)))
    return out


def set_limit(watts: int, index: int = 0, run=_run) -> tuple[bool, str]:
    """Change the limit through an elevated helper. Returns (ok, message)."""
    if IS_WIN:
        ps = (f"$p = Start-Process -FilePath nvidia-smi -ArgumentList '-i {int(index)} -pl {int(watts)}' "
              "-Verb RunAs -WindowStyle Hidden -Wait -PassThru; exit $p.ExitCode")
        rc, out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=180)
        if rc == 0:
            return True, ""
        if "cancel" in out.lower():
            return False, "The Windows admin prompt was declined, so the power limit wasn't changed."
        return False, f"nvidia-smi couldn't set {watts} W (exit {rc}): {out.strip()[-200:]}"
    rc, out = run(["sudo", "-n", "nvidia-smi", "-i", str(int(index)), "-pl", str(int(watts))], timeout=30)
    if rc == 0:
        return True, ""
    if "password" in out.lower() or "sudo" in out.lower():
        return False, ("Not permitted: changing the GPU power limit needs a sudoers rule that lets this user run "
                       "nvidia-smi without a password. The limit was left alone.")
    return False, f"nvidia-smi couldn't set {watts} W (exit {rc}): {out.strip()[-200:]}"


class PowerManager:
    """Applies the chosen profile while GPU-lane jobs run and puts the old limit back afterwards.
    Hook it up as a JobRunner listener (on_job); call recover() at start and shutdown() at exit."""

    def __init__(self, settings, data_dir: Path, run=_run, setter=None, grace: float = IDLE_GRACE_SEC):
        self.settings = settings
        self.file = Path(data_dir) / RESTORE_FILE
        self.run = run
        self.setter = setter or (lambda w, i: set_limit(w, i, run=self.run))
        self.grace = grace
        self._lock = threading.RLock()       # one apply/restore at a time
        self._jobs_lock = threading.Lock()
        self._active: set[int] = set()       # GPU-lane jobs running now
        self._timer: threading.Timer | None = None
        self.last_error: str | None = None
        self.last_action: str | None = None

    # ---------------------------------------------------------------- settings
    def profile(self) -> str:
        p = (self.settings.data.get("power") or {}).get("profile", DEFAULT_PROFILE)
        return p if p in PROFILE_KEYS else DEFAULT_PROFILE

    def set_profile(self, key: str) -> None:
        if key not in PROFILE_KEYS:
            raise ValueError(key)
        with self.settings.edit() as data:
            data["power"] = {**(data.get("power") or {}), "profile": key}
        with self._jobs_lock:
            busy = bool(self._active)
        if busy:  # a GPU encode is running: use the new choice now (or put the old limit back for "off")
            self._spawn(self.apply)

    # ---------------------------------------------------------------- restore record
    def pending(self) -> dict | None:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) and "original" in d and "applied" in d else None
        except (OSError, ValueError):
            return None

    def _write(self, rec: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec), encoding="utf-8")
        os.replace(tmp, self.file)

    def _clear(self) -> None:
        try:
            self.file.unlink()
        except OSError:
            pass

    # ---------------------------------------------------------------- apply / restore
    def apply(self) -> None:
        """Set the chosen profile's limit on GPU 0, remembering the limit that was there before us."""
        with self._lock:
            key = self.profile()
            if key == "off":
                self.restore()
                return
            gpu = query(self.run)
            if not gpu:
                self.last_error = "No NVIDIA GPU found (nvidia-smi didn't answer), so the power limit was left alone."
                return
            target = profile_watts(gpu)[key]
            rec = self.pending()
            if rec and abs(gpu["limit"] - rec["applied"]) > TOLERANCE_W:
                rec = None  # changed outside ReelDeal since: that is now the limit to come back to
                self._clear()
            if target is None or abs(gpu["limit"] - target) <= TOLERANCE_W:
                return  # already there
            original = rec["original"] if rec else gpu["limit"]
            # written before the change: if we crash right after, the next start still knows what to restore
            self._write({"index": gpu["index"], "original": original, "applied": target, "time": time.time()})
            ok, msg = self.setter(target, gpu["index"])
            if ok:
                self.last_error = None
                self.last_action = f"Set {target} W ({key}); {original:g} W comes back when the queue is idle."
            else:
                self.last_error = msg
                if rec:
                    self._write(rec)  # our earlier change is still in place
                else:
                    self._clear()

    def restore(self) -> None:
        """Put back the limit from before ReelDeal's change, unless someone changed it since."""
        with self._lock:
            rec = self.pending()
            if not rec:
                return
            gpu = query(self.run)
            if not gpu:
                self._clear()  # no GPU / no driver now: nothing we can or should do
                return
            if abs(gpu["limit"] - rec["applied"]) > TOLERANCE_W:
                self._clear()  # changed outside ReelDeal: leave their setting alone
                self.last_action = f"Left {gpu['limit']:g} W alone (changed outside ReelDeal)."
                return
            if abs(gpu["limit"] - rec["original"]) <= TOLERANCE_W:
                self._clear()
                return
            ok, msg = self.setter(int(round(rec["original"])), rec.get("index", 0))
            if ok:
                self._clear()
                self.last_error = None
                self.last_action = f"Put the power limit back to {rec['original']:g} W."
            else:
                self.last_error = msg  # keep the record: try again next idle / exit / start

    def recover(self) -> None:
        """App start: a restore record means we crashed (or exited) with our limit still set."""
        if self.pending():
            self.restore()

    def shutdown(self) -> None:
        with self._jobs_lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._active.clear()
        self.restore()

    # ---------------------------------------------------------------- job hook
    def on_job(self, job_id: int, job: dict | None) -> None:
        """JobRunner listener: first GPU job starting -> apply; queue idle for `grace` seconds -> restore."""
        if not job:
            return
        with self._jobs_lock:
            if job.get("state") == "running" and job.get("lane") == "gpu":
                if self._timer:
                    self._timer.cancel()
                    self._timer = None
                first = not self._active
                self._active.add(job_id)
                if first and self.profile() != "off":
                    self._spawn(self.apply)
            elif job_id in self._active and job.get("state") != "running":
                self._active.discard(job_id)
                if not self._active:
                    if self._timer:
                        self._timer.cancel()
                    self._timer = threading.Timer(self.grace, self._idle)
                    self._timer.daemon = True
                    self._timer.start()

    def _idle(self) -> None:
        with self._jobs_lock:
            self._timer = None
            if self._active:
                return
        self.restore()

    def _spawn(self, fn) -> None:
        threading.Thread(target=fn, name="reeldeal-power", daemon=True).start()

    def status(self) -> dict:
        gpu = query(self.run)
        watts = profile_watts(gpu)
        rec = self.pending()
        with self._jobs_lock:
            busy = len(self._active)
        return {
            "available": bool(gpu), "gpu": gpu, "profile": self.profile(), "gpu_jobs_running": busy,
            "profiles": [{"key": k, "label": lab, "desc": d, "watts": watts[k]} for k, lab, d, _s in PROFILES],
            "restore_pending": bool(rec), "restore_to": rec.get("original") if rec else None,
            "applied": rec.get("applied") if rec else None,
            "how": "Windows asks for admin once each time the limit changes." if IS_WIN
            else "Needs a sudoers rule for nvidia-smi (sudo -n); otherwise it's reported as not permitted.",
            "last_error": self.last_error, "last_action": self.last_action, "cpu": cpu_info(),
        }


# -------------------------------------------------------------------- CPU encodes
BELOW_NORMAL_PRIORITY_CLASS = 0x4000
_p_cores_cache: list | None = None


def _win_p_cores() -> list[int] | None:
    """Logical CPUs on the fastest cores, from Windows' own per-core EfficiencyClass. None unless the CPU
    is hybrid (two classes or more) and fits in processor group 0."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = k32.GetLogicalProcessorInformationEx
    fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.BOOL
    size = wintypes.DWORD(0)
    fn(0, None, ctypes.byref(size))  # RelationProcessorCore; first call only asks how big
    if not size.value:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if not fn(0, buf, ctypes.byref(size)):
        return None
    raw = buf.raw[: size.value]
    ptr = ctypes.sizeof(ctypes.c_void_p)
    cores: list[tuple[int, int]] = []  # (efficiency class, mask)
    off = 0
    while off + 8 <= len(raw):
        rel, sz = int.from_bytes(raw[off:off + 4], "little"), int.from_bytes(raw[off + 4:off + 8], "little")
        if sz <= 0:
            break
        if rel == 0:
            eff = raw[off + 9]
            groups = int.from_bytes(raw[off + 30:off + 32], "little")
            mask = int.from_bytes(raw[off + 32:off + 32 + ptr], "little")
            group = int.from_bytes(raw[off + 32 + ptr:off + 34 + ptr], "little")
            if groups != 1 or group != 0:
                return None  # >64 logical CPUs: don't guess
            cores.append((eff, mask))
        off += sz
    classes = {e for e, _ in cores}
    if len(classes) < 2:
        return None
    top = max(classes)
    return sorted(i for e, m in cores if e == top for i in range(ptr * 8) if m >> i & 1)


def _linux_p_cores() -> list[int] | None:
    """Intel hybrid CPUs on Linux list their P-cores in /sys/devices/cpu_core/cpus (e.g. "0-15")."""
    try:
        text = Path("/sys/devices/cpu_core/cpus").read_text().strip()
        Path("/sys/devices/cpu_atom/cpus").stat()  # only hybrid parts have both
    except OSError:
        return None
    out: list[int] = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        out.extend(range(int(a), int(b or a) + 1))
    return out or None


def p_cores() -> list[int] | None:
    global _p_cores_cache
    if _p_cores_cache is None:
        try:
            _p_cores_cache = [(_win_p_cores() if IS_WIN else _linux_p_cores()) or []]
        except Exception:
            _p_cores_cache = [[]]
    return _p_cores_cache[0] or None


def cpu_info() -> dict:
    pc = p_cores()
    return {"below_normal": True, "p_cores": pc, "logical_cpus": os.cpu_count()}


def tune_child(proc, lane: str | None) -> None:
    """Called right after a job's ffmpeg starts: CPU-lane encodes get below-normal priority (the PC stays
    responsive) and, on hybrid Intel CPUs, the P-cores only. Never raises: a failure just means default
    scheduling."""
    if lane != "cpu" or proc is None:
        return
    pc = p_cores()
    try:
        if IS_WIN:
            import ctypes
            k32 = ctypes.WinDLL("kernel32")
            h = ctypes.c_void_p(int(proc._handle))
            k32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS)
            if pc:
                k32.SetProcessAffinityMask(h, ctypes.c_size_t(sum(1 << i for i in pc)))
        else:
            os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
            if pc and hasattr(os, "sched_setaffinity"):
                os.sched_setaffinity(proc.pid, pc)
    except Exception:
        pass
