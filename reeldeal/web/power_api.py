"""4.1 GPU power profiles API.

GET /api/power  -> {available, gpu:{name, limit, default, min, max, count}, profiles:[{key, label, desc, watts}],
                    profile, restore_pending, restore_to, applied, gpu_jobs_running, how, last_error, cpu:{...}}
PUT /api/power  {profile: off|quiet|balanced|stock|max} -> same as GET. Only saves the choice: the limit itself
                changes when a GPU encode starts (or right away if one is running).
"""

from __future__ import annotations

from fastapi import HTTPException

from .. import power


def register(app, pm: power.PowerManager) -> None:
    @app.get("/api/power")
    def get_power():
        return pm.status()

    @app.put("/api/power")
    def put_power(body: dict):
        key = str(body.get("profile") or "")
        if key not in power.PROFILE_KEYS:
            raise HTTPException(400, f"Pick one of: {', '.join(power.PROFILE_KEYS)}.")
        pm.set_profile(key)
        return pm.status()
