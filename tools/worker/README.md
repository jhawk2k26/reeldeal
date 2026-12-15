# ReelDeal encode worker

Lets another computer (ubai's RTX 3090, a friend's PC) do the heavy ffmpeg work: shrinks, sample encodes and
VMAF scoring. The hub (the PC running the ReelDeal app) still plans every job, verifies the result and does the
safe swap; the worker only runs the ffmpeg/ffprobe commands it's handed. Design notes: `reeldeal/worker.py`
(the worker's API) and `reeldeal/remote.py` (the hub's side).

## How a job flows
1. The hub picks a lane. With a worker online, a shrink/sample goes to `<worker>:gpu` (or `:cpu`) if the worker
   can reach the video's share and really runs the encoder (an RTX 30 can't do `av1_nvenc`; the worker test-encodes
   each one at start-up). Setting `jobs.local_encodes`: `fallback` (default: this PC only when no worker can take
   it), `also` (both share the queue), `never`. A job with `params.worker = "<name>"` waits for that machine;
   `"local"` keeps it on this PC.
2. The job's work folder is `<source share>\.reeldeal-work\job-N` (with a `.plexignore`), so both machines see the
   same chunks. Chunk resume, verify and swap run on the hub exactly as for a local job.
3. The finished file is renamed (not copied) next to the original as `.reeldeal-tmp`, hashed, then swapped.
4. If the worker dies mid-job, the run fails ("Lost contact with ubai ... The original was not touched."), the
   worker is marked offline, and the normal auto-retry picks the job up again (on this PC, in `fallback` mode).

## Set up a Linux worker (Docker + NVIDIA Container Toolkit)
On the worker, from a clone of this repo:

    bash tools/worker/setup.sh      # asks for the NAS login once (kept in tools/worker/.env, mode 600, git-ignored)

On the hub (PowerShell, in the ReelDeal folder):

    .venv\Scripts\python -m reeldeal.remote add ubai http://100.104.54.4:8796 --push-ssh ubai
    .venv\Scripts\python -m reeldeal.remote list

`add` creates a 64-hex token, stores it in the hub's `settings.json` (`workers`) and, with `--push-ssh`, writes
`~/.reeldeal/worker.json` on the worker over ssh. The token is never printed. Restart the app after adding.

| What | Value |
|---|---|
| Port | 8796 (`REELDEAL_WORKER_PORT`) |
| Token file | `~/.reeldeal/worker.json` `{"name": "...", "token": "..."}` (`REELDEAL_WORKER_CONFIG`); in Docker `/config/worker.json` |
| Shares | `REELDEAL_SHARES="//192.168.0.88/Plex2026=/media/share"` (`;` between several) |
| ffmpeg | `REELDEAL_FFMPEG` / `REELDEAL_FFPROBE`, else `PATH` |
| Allowed callers | 127.0.0.0/8, 192.168.0.0/24, 100.64.0.0/10 (+ `REELDEAL_ALLOW`) |

Changing the NAS password later: edit `.env`, then `docker compose -f tools/worker/compose.yaml down`,
`docker volume rm reeldeal_media`, and run setup again. A password containing a comma won't work in the CIFS options.

## Windows worker (no Docker)
The worker is plain Python (fastapi + uvicorn) plus ffmpeg, so a Windows PC can be one: install ReelDeal, put the
token file in `%USERPROFILE%\.reeldeal\worker.json`, set `REELDEAL_SHARES=//192.168.0.88/Plex2026=\\192.168.0.88\Plex2026`
(the share maps to itself), and run `python -m reeldeal.worker`. Windows Firewall must allow inbound TCP 8796.

## Worker API (v1)
`GET /health` (no token), `GET /v1/info`, `POST /v1/run` (NDJSON stream), `POST /v1/kill`, `GET /v1/runs`.
Details in the docstring at the top of `reeldeal/worker.py`.
