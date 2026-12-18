# ReelDeal development plan

## Session handoff

**Review snapshot for main. Stop after the authorized push.** Based on 75f386f and the accumulated phase 1–7 changes. Development branch `codex/reeldeal-b13-review` in `.sync/phase1`. Original checkout edits preserved separately on local `codex/pre-snapshot-local`. No GitHub release.

- B13 remains mitigated. Shared bounded retry for sampling and calibration, isolated logs and validation. [External report](B13-REPORT.md) includes evidence, commands, measurements and limits. Recheck with a future FFmpeg build.
- B17, B19 and B20 fixed. B18 mitigated. Preserve ambiguous staging files for review. Legacy swaps without full hashes still require manual review. Windows 10 NVIDIA unverified.
- Focused runs 35 and 64 passed (overlapping). Full Windows suite 268 passed, 0 failed or skipped, one existing Starlette warning. Fresh temporary data, bundled tools on PATH and temporary installed Chrome override. Prior baseline 259 passed. Independent read-only recheck passed. Manual interruption after 1,024 copied bytes left a partial file. A full scan indexed only the unchanged original.
- Local portable candidate 0.5.0rc1 supersedes the two old builds. Verified 49 manifest entries, extracted CLI and synthetic scoring with both models. SHA-256 `33db3533b8074b8350a12236854765966f897b8f79da2ae8288f0eb13f53e5a7`. No further job authorized.

Replace this handoff after each session with the current branch, last completed ID, evidence, blockers and next ID. Start a new chat in this project at a phase boundary or when context grows large. Continue related jobs in the same chat.

### Reusable session prompt

> Read AGENTS.md and the handoff in PLAN.md. Resume the next unfinished job and work through the current phase only. Preserve existing edits. Follow the testing and independent review rules. Update the tracker and handoff, then stop. Keep output short. Do not push or publish.

## Tracker

Work in order unless a dependency requires a change. Each row depends on the preceding phase passing its checks. Mark jobs Pending, Active, Review, Blocked or Done. Replace the last column with brief test and review evidence. A phase closes only after its required checks and independent review pass. Record shared evidence once per phase.

| ID | Job and acceptance criteria | Status | Evidence or review |
|---|---|---|---|
| 0.1 | Create and cross-check the four workflow files | Done | Documentation only, checked locally |
| 0.2 | Inventory existing capabilities, local fixes and test prerequisites. Record baseline test results and platform gaps | Done | See phase 0 evidence |
| 0.3 | Recheck BUGS.md against the baseline, prioritize risks and independently review the baseline assessment | Done | See phase 0 evidence |
| 1.1 | Detect Windows, Python and missing prerequisites. Offer guided installation and actionable errors | Done | Windows and missing Python messages, launcher smoke passed |
| 1.2 | Lock runtime dependencies separately from development tools. Repair failed installs and refresh after pulls | Done | Two offline runtime installs, broken venv and dependency repair, pin drift passed |
| 1.3 | Verify download digest, both FFmpeg binaries and required codecs. Test interrupted downloads and repair | Done | Real tools, digest refusal, interrupted retry and backup rollback passed |
| 1.4 | Detect CPU and GPU capabilities. Verify CPU fallback without NVIDIA hardware | Done | Real CPU and GPU encodes, simulated NVENC failure in browser and API passed. B13 retry verified |
| 1.5 | Guide first launch through folders, TVs and optional Plex. Test local, mapped and network paths, diagnostics and repeat launch | Done | Chrome walkthrough, repeat scan, mocked mapped and UNC paths, B12 join passed |
| 2.1 | Align dashboard and cleanup matching. Compare IDs, runtime, editions and fingerprints. Flag uncertain matches for review | Done | Matching tests and Chrome check with distinct generated cuts passed |
| 2.2 | Verify retained copy, quarantine duplicates and support restore. Test configurable retention, concurrent deletion and last-copy protection | Done | Restore, retention, last-copy checks and two-process race passed |
| 2.3 | Prevent conflicts across submit, retry, cleanup and undo. Test same-size changes and simultaneous operations | Done | Concurrent undo conflicts, same-size changes, stale IDs and chunk invalidation passed |
| 2.4 | Simulate crashes, disconnected shares and full disks. Verify recovery preserves originals and correct job states. Correct safety docs | Done | Crash journals, offline drive and full disk before and during swap passed. README updated |
| 3.1 | Pause, resume and reorder jobs. Preserve work across restarts and respect safe stopping points | Done | Order, restart, hybrid lane and offline retry passed |
| 3.2 | Add overnight schedules and resource limits. Test midnight boundaries, restart and manual overrides | Done | Daily windows, total concurrency cap and override checks passed |
| 4.1 | Pause for Plex playback and resume safely. Handle Plex outages and respect manual pauses | Done | Fake Plex playback, outage, resume and manual pauses passed |
| 4.2 | Add optional folder monitoring and Windows startup. Ignore partial files, quarantine and self-generated changes | Done | Stable discovery, exclusions, mapped work path, role race and mocked Windows startup passed |
| 4.3 | Notify on completion and failure. Test opt-out and avoid duplicate alerts | Done | Chrome completion, final failure, opt-out and repeated events passed |
| 5.1 | Compare synchronized original and encoded frames. Show duplicate confidence and reasons | Done | Main-track previews, identity refusal and Chrome duplicate explanations passed |
| 5.2 | Track realized savings, estimated versus actual times and hardware performance. Account for quarantine and undo | Done | Retry timing, purge, recovery, undo and hardware totals passed |
| 5.3 | Export CSV and PDF reports. Verify totals and settings backup/restore without leaking credentials | Done | CSV and PDF totals, pagination, credential exclusion and restore passed |
| 6.1 | Add Windows CI, beginner instructions and troubleshooting. Test clean Git clone, ZIP and double-click launch | Done | Windows workflow and guide added. Offline clean clone, ZIP and shell launch passed |
| 6.2 | Prepare a versioned portable package or installer and release notes. Verify contents exclude private data | Done | 0.5.0rc1 portable ZIP and notes prepared. Reviewed all 49 entries |
| 6.3 | Offer update checks and opt-in upgrades. Test clean pulls, local-edit protection, database backup, migration and rollback | Done | Opt-in Git update, local edit refusal, backup, migration and rollback passed |
| 7.1 | Validate fresh installs and upgrades on Windows 10/11 with and without Git and Python as applicable. Hyper-V CPU guests and Windows 11 NVIDIA accepted | Done | Both guests passed queued CPU shrink with undo and clean B16 automated retry after fix. Windows 10 NVIDIA unverified. |
| 7.2 | Run full regression and recovery tests on disposable media. Independently review integrated changes and release contents | Done | B15 fixed. 249 passed, recovery and rebuilt ZIP independently rechecked |
| 7.3 | Summarize evidence, remaining limitations and release candidate. Stop for explicit publication approval | Done | Candidate ZIP SHA-256 rechecked against phase evidence and matched. Publication on hold |

## Phase evidence

Keep one line per phase with the tested revision or diff, test totals, manual checks, reviewer outcome and outstanding issues. Mark untested environments explicitly.

### Phase 0 baseline

- Existing app includes a local browser UI, SQLite scans, TV compatibility, footage, samples and savings estimates, CPU/NVENC encoding, queued retries and resume, verified swaps, quarantine, undo, duplicate cleanup and optional Plex refresh.
- Only the working tree adds duplicate deletion locking and year/edition filters (cleanup.py), file-level submit/undo guards (jobs.py) and output digest checks when present (swap.py). These are absent from 75f386f.
- Tested Windows build 26300, Python 3.14.6 in the existing venv, FFmpeg/ffprobe 9.1 from tools/ffmpeg/bin prepended to PATH. pip check passed. Tests need both requirements files and Playwright Chromium for UI. Use fresh REELDEAL_DATA and simple temporary paths. Windows 10, clean installs, GPU-free hosts, network shares and live Plex untested.
- Prioritize B01/B14 (intact copy lost), B03 and B05 before trusting cleanup or concurrent jobs. B07 and B09 are high setup risks. See BUGS.md for disposable probes, isolated setup checks and static findings.
- 75f386f plus local edits. Focused cleanup/jobs/swap 31 passed. Initial full run 177 passed, 12 failed (nine chunk tests under a path containing # and three missing Chromium). Two shrink failures also reproduced on archived HEAD. Plain temp rerun 185 passed, four failed (Chromium and sample scoring). No skips, one Starlette deprecation per full run. Isolated sample retry passed. Chromium download failed. All three UI tests passed with Playwright channel chrome via a process-only override.
- Final full suite with plain temp paths and installed Chrome via temporary Playwright launch override passed 189, failed 0, skipped 0, one deprecation warning. Independent read-only review passed. Reviewer flagged B14, confirmed with disposable quarantine via API. Add durable B02/B05/B06 regression tests in phase 2. No application changes.

### Phase 1 setup

- 75f386f plus inherited edits and setup diff. Setup and encoder focus 33 passed, expanded setup 13 passed. Initial full run 189 passed and nine known B12 failures. Plain path 203 passed. Final suite including B12 under a hash path **204 passed, 0 failed, 0 skipped**, one Starlette warning. Temporary Chrome override as phase 0. Independent review passed after local environment guard, FFmpeg folder backup, API fallback and B12 rechecks.
- Two isolated runtime installs used wheels rebuilt locally from baseline packages. Repeat launcher scan probed one disposable clip then skipped it unchanged. Public PyPI unavailable. Live GitHub download, Windows 10, physical GPU-free host, real shares and live Plex untested. Download interruption, missing NVENC and network mappings simulated. Keep B13 open.

### Phase 2 media safety

- 75f386f plus inherited edits and phases 1-2. Focused 72 passed, then four conflict checks passed. Final full suite **223 passed, 0 failed, 0 skipped**, one Starlette warning, temporary Chrome override as phase 1. Chrome verified distinct cuts, hold, retention and restore. Two processes left one live copy. Independent review passed after rechecking identity races, journal and retry handling, retired IDs and disk-full rollback. Disconnects and full disks simulated. Real shares and live Plex untested.

### Phase 3 queue controls

- 75f386f plus inherited edits and phases 1–3. Seven focused checks passed. Final full suite **230 passed, 0 failed, 0 skipped**, one Starlette warning, temporary Chrome override as phase 1. Mobile Chrome verified scheduling, reordering, pause and resume across reload. Real FFmpeg resumed after restart and simulated offline preflight. Independent review passed after hybrid encoder, saved work and join boundary fixes. Clock boundaries simulated. Non-chunked work finishes safely.

### Phase 4 automation

- 75f386f plus inherited edits and phases 1-4. Focused queue/Plex 10 passed, automation/Chrome 5 passed, rechecks 7 passed. Independent review passed after mapped work folder, source role, missing startup key and Plex redirect fixes.
- Initial full run 196 passed, 39 skipped without FFmpeg on PATH. Final full suite **235 passed, 0 failed, 0 skipped**, one Starlette warning. Use bundled tools/ffmpeg/bin on process PATH, fresh temporary data and installed Chrome override as phase 1. Real clip imported once. Chrome confirmed playback hold, resume and alerts only after final failure. Simulated Plex, mappings, desktop notifications and registry. Live sign-in, Plex and physical shares untested.

### Phase 5 comparisons and reports

- 75f386f plus inherited edits and phases 1-5. Focused checks passed (20 frame/cleanup, 25 queue/report, 5 ledger/export, 3 review fixes, 1 retry timing). Independent review passed after main-track selection and recovered purge size fixes. Chrome checked disposable FFmpeg pairs, duplicate labels, totals, downloads and restore. Three PDF pages rendered within margins.
- Initial suite 238 passed, one known B13 failure. Final **241 passed, 0 failed, 0 skipped**, one Starlette warning, same PATH and temporary Chrome override as phase 4. No live Plex or physical share tests. Backups cover TV profiles and numeric scan preferences. Earlier duplicate purges and interrupted timings cannot be reconstructed.

### Phase 6 distribution and updates

- 75f386f plus inherited edits and phases 1-6. Setup 13 passed, package/update 5 passed. Full run 245 passed before the spawn failure test. Final **246 passed, 0 failed, 0 skipped**, one Starlette warning, phase 4 PATH and Chrome override. Independent review passed after setup locking and rollback on denied migration launch. ZIP integrity, runtime coverage and privacy checked.
- Disposable Git bundle clone and extracted ZIP scans passed with rebuilt offline wheels and preloaded FFmpeg. Windows shell opened ReelDeal.cmd without arguments and /api/status returned HTTP 200 and 0.5.0rc1. Local bundles exercised fast-forward and rollback because sandbox blocked Git shell transport. Hosted CI, public downloads and live update endpoints untested. ZIP upgrades are manual.

### Phase 7 release validation

- 75f386f plus inherited edits and phases 1-6. Windows 11 build 26300, RTX 5080, Python 3.14.6. Focused 100 passed. Full **246 passed, 0 failed, 0 skipped**, one Starlette warning, phase 4 PATH and Chrome override. B13 did not recur.
- ZIP fresh install and 75f386f database migration passed with Git off PATH, offline wheel URI and preloaded FFmpeg. Both scanned a generated clip with unchanged hash. Prior scan retained and SQLite integrity passed. Local Git bundle upgrade and rollback passed. Missing Python and NVENC simulated. Windows 10, physical GPU-free hosts and public downloads unverified.
- Original rc1 in `dist` is superseded due to B15. Same Windows 11 GPU host, development copy plus queue lock. Focused 3 passed, full **249 passed, 0 failed, 0 skipped**, one Starlette warning with phase 4 PATH and Chrome override. Second-process encode refusal, forced exit recovery and timed-out shutdown passed. Extracted CLI refused a second launch with simulated swap journal and original hash unchanged. SQLite integrity passed.
- Independent review passed for B15, simulated swap and all 49 entries in `dist/B15-check/ReelDeal-0.5.0rc1.zip`. SHA-256 `51540c1968c8dac61daeaa871413161725b4a85c671e6f9f47d0df4507cd9216`. Older versions lack the lock. Publication requires explicit approval.
- 7.1 B15 ZIP digest matched. Disconnected Hyper-V Windows 10 Pro 22H2 (19045) and 11 Pro 26H2 (26300) passed missing-Python guidance, Git-free setup and scan with offline Python 3.14.6, cached wheels and preloaded FFmpeg. Baseline 75f386f scans using RC dependencies survived migration with identity, new schema column and SQLite integrity verified.
- Both guests rejected both NVENC probes and selected CPU for sample and shrink. Fresh and upgraded runs used ReelDeal arguments with FFmpeg directly, decoded 72 HEVC frames each and preserved input hashes. Separate synthetic Git bundle fixtures verified upgrade, backup and failed-migration rollback on both. Full host rerun **249 passed, 0 failed, 0 skipped**, one Starlette warning, phase 4 Chrome and PATH setup. Independent review accepted VM coverage.
- Final 7.1 checks on both guests matched 44 candidate runtime files. Uncached PyPI installs passed. GitHub TLS failed initially (B16). After Windows validated the endpoints, both FFmpeg 9.1 retries passed SHA-256 verification. Launcher scans passed. Loopback API jobs selected CPU automatically, queued and completed libx265 shrink with 144 decoded frames, 10-bit HEVC and audio. Quarantine and undo hashes matched originals. SQLite integrity passed.
- Phase close on unchanged B15 build. Full host suite **249 passed, 0 failed, 0 skipped**, one Starlette warning, same Chrome and PATH setup. Independent review passed. Windows 11 NVIDIA accepted. Windows 10 NVIDIA and physical GPU-free systems unverified by agreement. No publication authorized.
