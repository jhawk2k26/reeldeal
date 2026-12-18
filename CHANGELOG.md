# ReelDeal changelog

Keep unreleased changes here until a version is released. Group user-visible entries under Added, Changed or Fixed. Include upgrade or recovery instructions when needed. Track pending work in [PLAN.md](PLAN.md) and unresolved issues in [BUGS.md](BUGS.md).

## Unreleased

### Reliability review

- Samples and calibration retry a Windows invalid-handle crash once with one VMAF thread. Invalid frame logs now fail the window. Cached scoring windows from earlier builds are recomputed on demand.
- Clearing history no longer recycles job numbers. Failed duplicate moves discard unused recovery records only after checking both paths.
- Swaps check staging identity before cleanup. Interrupted staging copies may require manual review and are excluded from scans. See README.md.

### Added

- 0.5.0rc1 portable Windows ZIP candidate with guided setup, queue controls, safer cleanup and reports. Requires Python 3.14 and internet on first launch. Media tools and personal data are excluded.
- Optional --check-update and --upgrade commands. See README for Git and ZIP backup and recovery steps.

- Compare original and encoded frames in Queue. Clean up now explains duplicate confidence.
- Settings shows recorded savings and hardware speed, exports CSV and PDF reports, and backs up TV profiles and numeric scan preferences without Plex credentials or folder paths.

- Optional Plex playback pauses, automatic discovery of new videos and Windows sign-in launch through `Startup.ps1`. See README for setup and removal.
- Choose in-app, desktop or no job alerts per browser in Settings. Keep the page open for alerts.

- Pause the queue or individual waiting jobs and chunked encodes, resume them and move waiting jobs up or down. Completed chunks and queue choices survive a restart.
- Queue now supports daily hours across midnight and a total limit on simultaneous jobs. Run outside hours lasts until the next opening and respects manual pauses. Other active work finishes safely.

- Project instructions, a phased development plan and a register of issues to verify.

- Windows prerequisite guidance, pinned runtime packages and optional development tools. Reopen ReelDeal.cmd after a pull or failed install. Use setup-venv.ps1 -Dev for tests.
- First-run folder, TV and optional Plex guidance, encoder diagnostics in Settings and CPU fallback when NVENC is unavailable.

- Clean up can verify and quarantine exact duplicates, then restore them. The default protection period is 30 days. See README for settings and permanent deletion.

### Fixed

- Sample scoring retries the affected window once if FFmpeg exits with Windows error 0xC0000008.
- On fresh Windows installs, FFmpeg setup now reloads trusted certificates after Windows fetches a missing GitHub issuer. TLS and SHA-256 verification stay enabled.
- A second ReelDeal runner now refuses to start or recover live jobs in the same data folder. Close older versions before upgrading.
- Verify both FFmpeg tools, required capabilities and the download digest. Failed downloads can be retried. Replaced tools remain under tools/ffmpeg/bin.backup-*.
- Allow chunked encodes in work folders containing a number sign.
- Dashboard and Clean up now agree on possible duplicates. Cleanup, Undo and interrupted swaps check file identity and refuse conflicting operations. Older records without full hashes require manual review.
