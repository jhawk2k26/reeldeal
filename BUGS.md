# ReelDeal issue register

The review snapshot supersedes the 75f386f baseline. Earlier builds lack these protections. All media tests used disposable files.

| ID | Priority | Status | Observation and verification step | Job |
|---|---|---|---|---|
| B01 | High | Fixed | Empty and same-size substituted survivors refused. Both copies hashed before quarantine | 2.2 |
| B02 | High | Fixed | Opposite requests from two threads and two processes left one live and one held copy. Second request returned 409 | 2.2 |
| B03 | High | Fixed | Review flag and metadata checks. Chrome disabled a distinct generated cut. Full hashes required to move | 2.1 |
| B04 | Medium | Fixed | Shared matching excludes missing years and separates editions on both pages | 2.1 |
| B05 | High | Fixed | Concurrent undo blocks submit, retry, cleanup and a second undo. Unresolved journals guard rescanned paths | 2.3 |
| B06 | Medium | Fixed | Same-size replacement and missing output digest refused. Legacy edge-only records require manual review | 2.3 |
| B07 | High | Fixed | Broken interpreter and removed GuessIt repaired offline. Lock drift detected. | 1.2 |
| B08 | Medium | Fixed | Both real binaries and required capabilities checked. Missing encoder and broken-pair repair tests passed. | 1.3 |
| B09 | High | Fixed | Missing, malformed and mismatched digests rejected. Interrupted transfer and verified retry passed offline. | 1.3 |
| B10 | Medium | Fixed | Two isolated installs from local wheels passed with runtime pins only. Public index untested. | 1.2 |
| B11 | Low | Fixed | README covers restoration, retention, verification and irreversible manual purge | 2.4 |
| B12 | Medium | Fixed | FFmpeg join passed under a hash and apostrophe using absolute file entries. Independent recheck passed. | 1.5 |
| B13 | Medium | Mitigated | NVENC scoring 0xC0000008, single-thread retry fault test passed. Both dumps unwind via matching x64 PE records from ntdll+16a50a through KERNELBASE SetEvent+0xd to FFmpeg (stamp 6affd8c5) +25eb0fa, +25ec4b9, +32e6c1e, +25f0802. Contended mutex unlock after worker count decrement matches [libvmaf runner](https://github.com/Netflix/vmaf/blob/master/libvmaf/src/thread_pool.c#L96-L100). 2026-12-18 repro on same build, four concurrent FFmpeg scorers, 5/1,000 exited 0xC0000008 without debugger. Use 3 s 640x360 24 fps testsrc2, ultrafast H.264 reference, HEVC NVENC transcode, Sampler._score first command (16 threads, distinct JSON), expect exit 0. Three more crashes in 1,163 traced starts (each worker stopped at first fault or 600). All three show cross-thread use after close on process-local 0x444. Example worker2/trace47.json (ignored local diagnostics), newest-first indices 112/14/11 show TID 8500 opened then closed 0x444, TID 31872 hit BADREF on it without reopen, same TID raised first and second chance 0xC0000008 at address ending a50a. Controlled repro (ignored B13close917/probe, trace0): paused TID 41088 at +25eb0f4 with event 0x444 loaded for SetEvent after releasing the lock. TID 42840 destroyed the same pool mutex. CloseHandle return RVAs +25eacfb, +25ec056, +32e701a, +32e1d89, +817a26 verified against PE unwind data. Resumed worker after mutex destruction, same invalid handle exit. Newest-first open/close/BADREF indices 117/8/6, no reuse. Confirms teardown race under controlled timing, function attribution by [libvmaf source](https://github.com/Netflix/vmaf/blob/master/libvmaf/src/thread_pool.c#L178-L216) and binary layout, no symbols. Earlier spontaneous faults consistent. | 1.4 |
| B14 | High | Fixed | Empty, changed and disconnected replacements preserved the quarantined original and Undo | 2.2 |
| B15 | High | Fixed | Baseline and original rc1 requeued a live encode on second-process recovery. Development build holds a queue lock through worker shutdown. Live encode, crash restart, shutdown timeout and independent simulated swap recheck passed. Close older builds first. | 7.2 |
| B16 | Medium | Fixed | Baseline repeated issuer error 20 after Windows curl with guest UTC within 17 ms of host. Only the retry now creates a fresh verified SSL context. Three regression cases failed before the fix and passed afterward. Clean Windows 10 (19045) and 11 (26300), Python 3.14.6, uncached media.install both recovered API and archive automatically, verified identical FFmpeg 9.1 SHA-256 (f9a83be8…9785e48) and validated both tools. | 7.1 |
| B17 | High | Fixed | History could recycle a job ID before old work cleanup finished. Clear the highest cancelled ID, reopen and submit. The new ID must be higher. See test_history_never_reuses_work_directory | Review |
| B18 | High | Mitigated | Substitute the staged file while refusing the first rename. Cleanup must preserve both copies. Interrupted staging files stay out of scans. External filesystem changes between verification and a path operation remain possible | Review |
| B19 | Medium | Fixed | Deny a duplicate rename with source unchanged and destination absent. No unused hold remains. Ambiguous or disconnected moves retain recovery records | Review |
| B20 | Medium | Fixed | GPU test gates used the encoder list on builds with no working device. Real encode tests now use the application one-frame probe. Physical GPU-free host unverified | Review |

For new issues record the smallest reproduction, expected behavior, severity and owning job. Close only with evidence. Keep release summaries in [CHANGELOG.md](CHANGELOG.md).

## B13 mitigation comparison

FFmpeg 9.1 full, Windows 11, RTX 5080. Disposable 24 fps testsrc2 -> ultrafast x264 -> hevc_nvenc CQ 28. Timed scoring through JSON read, excluding encodes. Used Sampler._score with a subprocess runner vs the same command with vmaf_filter(threads=1), in 16/1/1/16 blocks. Each policy used the same files. Times include startup and any retry.

| Window and load | Completed per policy | Current retry | One VMAF thread |
|---|---:|---:|---:|
| 360p 3 s, four concurrent | 1,000 | 50.395 s total (19.84/s) | 109.282 s total (9.15/s) |
| 1080p 10 s, serial | 6 | 1.35 s mean | 22.16 s mean |
| 2160p 3 s, serial | 4 | 2.00 s mean | 27.29 s mean |

Six 360p first attempts exited 0xC0000008. All recovered in 0.70–0.81 s per affected window including retry. No other benchmark failures. Every result contained the expected 72 or 240 frames. Both models matched the first successful result for each clip exactly on every logged frame, including retries. This measures agreement on synthetic clips, not perceptual ground truth or a guarantee against future failures.

Separate FFmpeg -benchmark runs (two per mode, 1080p) averaged 1.84 vs 0.42 GiB peak RSS and 20.62 vs 24.51 CPU seconds (user + system) per 10 s window. One thread reduced simultaneous CPU demand, but total CPU savings depended on duration (3 s clip used 6.23 vs 3.76 CPU seconds).

**Keep the current targeted retry.** It recovered every observed crash at much higher throughput. Always using one thread would add about 125 s of scoring per six 1080p windows here. Keep B13 mitigated and open. Recheck a future FFmpeg build with this workload before retiring the fallback.

[External crash report and reproduction](B13-REPORT.md). Review found that calibration and a direct FFmpeg test bypassed the fallback. Both calibration paths, the quality test and sampling now share one bounded retry. Each window uses a new log directory. Invalid or incomplete model pairs cannot enter a new pooled score. The direct test previously failed once with 3221225480 and passed on rerun. The benchmark above predates this refactor.
