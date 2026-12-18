# B13 | Intermittent Windows STATUS_INVALID_HANDLE during FFmpeg libvmaf scoring

## Request for independent evaluation

Can maintainers confirm whether this Windows build can destroy its worker pool mutex while the last worker is still returning from unlock? Is there a released fix or a build whose shutdown waits for all workers to finish? Please identify a suitable fixed build and the tests that would justify removing the workaround. A single successful run cannot distinguish the versions.

## Impact and scope

ReelDeal scores a transcoded video against its reference with FFmpeg. Occasionally the scoring process exits with Windows status 0xC0000008 (STATUS_INVALID_HANDLE, unsigned 3221225480, signed -1073741816). A failed attempt can leave incomplete output. This is a child process failure during quality measurement. It can cost a window retry or fail a job. No original media loss was observed. All reproductions used generated clips.

The issue first appeared in a workflow using NVIDIA HEVC encoding. Encoding finished before scoring began. The failing command decodes both inputs and runs libvmaf without requesting a hardware encoder or hardware decoding. A direct test using only H.264 also returned the same status. The status alone cannot identify the cause of every crash.

## Environment

- Windows 11 build 26300, NVIDIA RTX 5080. Python 3.14.6 for the application harness.
- Gyan FFmpeg 9.1 full build, x64, libavfilter 12.8.100, libavcodec 63.24.100. Executable SHA-256 3AB4A9C404504EBFF6662D6A48661DB952F88EE7FB7D5949A711CAD7A763B2CF on the comparison host. Earlier dump analysis recorded PE timestamp 6affd8c5.
- VMAF v0.6.1 and vmaf_4k_v0.6.1 models in one filter invocation. The model names do not establish the linked libvmaf revision. That revision and the build's precise source mapping need confirmation.
- The comparison used ReelDeal's development tree based on 75f386f with the sample retry already present. It predates the later shared calibration helper and stricter JSON validation. The timings below describe the comparison run.

## Minimal reproduction with supported FFmpeg options

Use PowerShell with FFmpeg on PATH. All outputs go into a new temporary directory. Start with one run, then repeat with four independent scorers using separate JSON names. Expect exit 0 and 72 frames with both metrics. An occasional invalid-handle exit is the failure of interest. No debugger or private media is required.

~~~powershell
$work = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ([guid]::NewGuid()))
Push-Location $work.FullName
try {
    ffmpeg -nostdin -v error -f lavfi -i 'testsrc2=size=640x360:rate=24:duration=3' -c:v libx264 -preset ultrafast ref.mkv
    if ($LASTEXITCODE) { throw 'Reference generation failed' }
    ffmpeg -nostdin -v error -i ref.mkv -c:v hevc_nvenc -cq 28 enc.mkv
    if ($LASTEXITCODE) { throw 'HEVC generation failed' }
    $graph = '[0:v]format=yuv420p10le,setpts=N/(24*TB)[d];[1:v]format=yuv420p10le,setpts=N/(24*TB)[r];[d][r]libvmaf=model=version=vmaf_v0.6.1\\:name=vmaf|version=vmaf_4k_v0.6.1\\:name=vmaf_4k:shortest=1:n_threads=16:log_fmt=json:log_path=result.json'
    ffmpeg -hide_banner -nostdin -v error -i enc.mkv -i ref.mkv -lavfi $graph -f null -
    $status = $LASTEXITCODE
    'Exit 0x{0:X8}' -f $status
    if ($status -eq 0) { (Get-Content result.json -Raw | ConvertFrom-Json).frames.Count }
} finally {
    Pop-Location
}
~~~

For the control, replace n_threads=16 with n_threads=1 and change the log name. This changes only the libvmaf worker setting. Keep the decoder, graph, inputs, frame order and both models unchanged. A machine without NVENC can try a software H.264 transcode, but should report it as a different experiment. The comparison paired by frame number to avoid mismatched timestamps from container rounding.

## Evidence and interpretation

1. In an earlier native stress run, 5 of 1,000 scoring processes exited with the status above. A separate traced run recorded 3 crashes in 1,163 starts. Each traced worker stopped at its first failure or 600 launches. These trials differ in instrumentation and stopping rules. Do not pool their rates.
2. Two earlier dumps unwound via x64 PE records from ntdll+16a50a through KERNELBASE SetEvent+0xd to FFmpeg offsets +25eb0fa, +25ec4b9, +32e6c1e and +25f0802. Three traces showed the same process-local handle value 0x444 closed on one thread before an invalid reference on another, without an intervening reopen. Handle values are local to each process.
3. In a controlled run a worker paused at FFmpeg+25eb0f4 after releasing the lock with the event handle loaded for SetEvent. Another thread destroyed that pool mutex. Resuming the first worker produced the same invalid-handle exit. Closing return offsets were +25eacfb, +25ec056, +32e701a, +32e1d89 and +817a26. This demonstrates the failure under the chosen schedule. It does not prove every spontaneous failure has that cause.
4. The proposed explanation is a gap between decrementing a worker count and finishing a contended unlock. A shutdown thread can observe completion while an exiting worker still needs the event. Attribution uses source layout and binary evidence without private symbols. Compare the [worker exit path](https://github.com/Netflix/vmaf/blob/master/libvmaf/src/thread_pool.c#L96-L100) and [pool destruction](https://github.com/Netflix/vmaf/blob/master/libvmaf/src/thread_pool.c#L178-L216). These are moving references, not a verified source revision for this binary.

## Mitigation experiment

A used 16 VMAF threads and retried the affected window once at one thread on the specific Windows status. B used one thread from the start. Both read the same generated files. Each workload ran in A/B/B/A order. We timed process startup through JSON parsing, including retries, excluding input generation and encoding. Each concurrent block ran 500 windows. Serial blocks ran three windows at 1080p and two at 2160p.

| Clip and load | Block wall seconds in A/B/B/A order | A | B |
|---|---|---|---|
| 640×360, 3 s, four scorers | 25.336 / 55.036 / 54.246 / 25.059 | 19.84 windows/s | 9.15 windows/s |
| 1920×1080, 10 s, serial | 4.041 / 65.476 / 67.499 / 4.030 | 1.35 s/window | 22.16 s/window |
| 3840×2160, 3 s, serial | 4.007 / 54.542 / 54.629 / 3.997 | 2.00 s/window | 27.29 s/window |

A had four first-attempt failures in block one and two in block four at 360p. All six returned 0xC0000008 and succeeded on the single-thread retry. Total affected-window time was 0.701–0.811 s. Both policies returned 1,000 complete results each at 360p, six each at 1080p and four each at 2160p. No additional failures occurred. B observed zero crashes. Zero observations do not establish zero risk, especially with overlapping processes on one host.

Every logged frame matched the first successful result for its clip for both models. Maximum absolute difference was zero at the JSON precision, including recovered windows. Reference means for the two models were 97.57 / 99.36 at 360p, 96.13 / 98.28 at 1080p and 94.04 / 97.20 at 2160p. Frame counts were 72, 240 and 72. This establishes agreement on those inputs. It does not establish perceptual accuracy for HDR, real film grain, variable frame rates or other models.

Separate FFmpeg -benchmark measurements at 1080p used two runs per setting. A 10 s window averaged 1.84 GiB vs 0.42 GiB peak RSS and 20.62 vs 24.51 CPU seconds (user plus system) for 16 vs one thread. A 3 s window consumed 6.23 vs 3.76 CPU seconds. Fewer concurrent workers reduced peak memory. Total CPU time depended on the workload. The six-window 1080p estimate adds about 125 s of scoring for a single quality trial if always using one thread. This estimate excludes cache hits and other job stages.

## Workaround and remaining risks

Keep the targeted fallback. Compare the low 32 bits of the process exit code, respect cancellation, use a new log, and retry only the scoring step once. A second failure is surfaced to the caller. Queue-level retries are separate. Reject missing, malformed, empty, discontinuous or nonfinite scoring data before pooling. A syntactically valid shortened sequence can still require an independent frame-count check because the production graph uses shortest=1.

The workaround tolerates a rare crash and does not repair the dependency. One thread still has a worker setting and is not proven immune. Check a candidate upstream build on the same inputs with fresh log names, report first-attempt and final failures separately, compare both models frame by frame and rerun serial timings. Include Windows 10 with NVIDIA and a second CPU configuration if available. No dumps, user paths, media, tokens or databases are required for this report.
