# C922 Full HD webcam preview baseline

Measured on Windows 11 on 2026-11-24 (local time) with the Logitech C922 and FFplay 7.0.1. The user confirmed the preview was visible and judged its performance suitable as a baseline for Skyber's standard **1920 × 1080 at 30 fps** webcam profile.

## Setup

DirectShow reported two Full HD modes on this device. MJPEG supports up to 30 fps, while uncompressed YUYV422 supports up to 5 fps. FFplay negotiated 1920 × 1080 MJPEG at 30 fps and decoded it into a local preview window. The measurement used a 960 × 540 window with the Full HD source and no audio, re-encoding, or network transport.

To open the same capture mode with per-frame timestamps in the console, run this in Windows PowerShell:

```powershell
ffplay -hide_banner -nostats -f dshow -video_size 1920x1080 -framerate 30 -vcodec mjpeg -an -vf 'showinfo=checksum=0' -i 'video=c922 Pro Stream Webcam'
```

For the measured run, a local helper read the frame numbers and presentation timestamps from FFplay's `showinfo` filter. It calculated the change in frame number divided by the change in source timestamp over intervals of at least one second, updated the on-screen **Capture FPS** label, and saved each result to CSV. This measures the cadence of decoded frames reaching the filter on the source timeline. It does not measure screen refresh, displayed FPS, or camera-to-screen latency.

## Results

| Metric | Observed |
| --- | ---: |
| Recorded intervals | 38 |
| Source time covered | 40.03 s |
| Frame advances | 983 |
| Average over the full sample | 24.56 fps |
| Per-interval range | 5.73–30.00 fps |
| Intervals at or above 29.5 fps | 27 of 38 |
| Intervals below 20 fps | 10 of 38 |

Several intervals delivered about 30 fps, including the final three. The run also had dips, including intervals near 15 fps. The measurement did not isolate their cause.

## What this establishes for Skyber

Use the C922's MJPEG mode as a reference for native Full HD capture on Windows. The local run shows that the camera and FFplay can negotiate and preview this mode, with the user finding the result suitable. Sustained 30 fps remains to be verified.

For the [Kyber media reference proof](KYBER_MEDIA_UPSTREAM_COMPARISON.md), use the same resolution and camera mode and compare capture, encode, transport, decode, and displayed frame cadence. Measure latency and resource use separately. The FFplay baseline does not exercise the Skyber/Kyber call path.

## Raw pipe reference and Kyber trial

On 2026-11-29, a separate DirectShow test copied ten seconds of Full HD MJPEG to a null sink after stopping a stale FFmpeg capture process. The CMD binary pipe test then sent **450 YUV420P frames** through NUT to FFplay. All 450 reached FFplay's video filter, with no NUT errors, and the user reported no perceptible lag. The nominal media timeline was 30 fps. FFmpeg reported **25 fps in wall-clock time** (0.83× real time) and **0.001193%** NUT overhead. YUV420P at 1920 × 1080 carries 3,110,400 bytes per frame, or 93.3 MB/s at 30 fps.

The Skyber harness now accepts `--camera-source ffmpeg` on the existing upstream camera proof. FFmpeg captures DirectShow MJPEG and passes timestamped YUV420P over a native Windows pipe. The avconv probe validates the NUT stream, uses a single pending raw frame and drains H.264 independently of camera reads. It counts any replaced raw frame. The live publisher sends immediately in encoded order through authenticated localhost Kymux. KyCom feeds the existing VLC player. The microphone track uses synthetic audio in this trial.

Use the existing pinned Windows rootfs and staged A1 codec library. From the C-1 checkout, run the VLC peer build in WSL:

```bash
bash scripts/build-a1-vlc-peer.sh target/a2-2/win build/kyber-rootfs
```

Then run these commands in the interactive Windows session:

```powershell
.\scripts\build-kyber-avconv-frame-probe.ps1
py -3 scripts/test-a1-nut-source.py target/a2-2/win/skyber-avconv-frame-probe.exe
py -3 scripts/test-a1.py target/a2-2/win/skyber-a1-vlc-peer.exe --upstream-avconv-camera --upstream-vlc-presentation --camera-source ffmpeg --camera-duration 15
```

Set `--camera-duration 300` for the five-minute trial. The harness resolves FFmpeg from `PATH` and uses the C922 by default. Use `--ffmpeg` and `--camera-device` to select a different executable or DirectShow camera. Existing invocations without `--camera-source` still use the Media Foundation comparison path.

The output directory contains `camera-summary.json`, `resource-samples.json` and separate process logs. The summary matches frames by media PTS and uses Windows performance-counter timestamps for stage timing. Ingress starts after FFmpeg capture, MJPEG decode, conversion and the NUT pipe. Display marks VLC's reported display callback. The timing excludes time inside the camera and the monitor, and the GPU figures show the busiest reported engine per process at each sample. A zero sample count means Windows reported no applicable GPU samples. The five-minute target is at least 29.5 displayed fps after startup, p95 display gaps at most 50 ms and no gaps larger than 100 ms.

The user observed no perceptible lag in the first Full HD preview through the complete Kyber path. VLC received and decoded all 450 frames and reported 449 displayed. The first run's interleaved diagnostic log prevented a reliable cross-process latency calculation. Later runs recorded separate logs to correlate each frame.

### Five-minute Windows result

The C922 negotiated Full HD MJPEG at 30 fps but delivered **15.00 fps** to avconv over this run. All **4,500** source frames were submitted, encoded, sent, received, decoded, and reported displayed, with **zero** raw slot replacements and no unmatched frame timestamps. VLC used D3D11VA hardware decoding. After the first two seconds, the display cadence was **15.00 fps**, with an **86.35 ms p95 gap** and **107.79 ms maximum gap**. This run did not meet the sustained 30 fps target.

| Stage timing | p50 | p95 |
| --- | ---: | ---: |
| Avconv ingress to H.264 packet drain | 2.00 ms | 2.68 ms |
| Packet drain to Kymux send | 0.27 ms | 0.45 ms |
| Kymux send to VLC receive callback | 0.62 ms | 0.95 ms |
| Avconv ingress to VLC display callback | 6.72 ms | 10.81 ms |

| Process | Sampled CPU time | Peak working set |
| --- | ---: | ---: |
| FFmpeg capture and conversion | 6.80 s | 81.5 MiB |
| Kyber avconv with software x264 | 8.69 s | 37.9 MiB |
| Kymux sender peer | 0.63 s | 66.8 MiB |
| Receiving peer with KyCom and VLC | 1.00 s | 98.2 MiB |

The first displayed frame took 153.42 ms from avconv ingress to VLC's callback. The receiver's busiest GPU engine peaked at 5.27% in the sampled intervals. The other processes had no reported GPU engine samples. These figures include instrumentation and apply to this localhost run.

The webcam reopened after the run. An independent five-second DirectShow packet-copy check counted **76 original MJPEG packets**, about 15 fps under the same conditions. This check excluded conversion, encoding, Kymux, and VLC. The reduced cadence was already present in the DirectShow feed. A separate window-close check ended the peers and released the camera for the next run.
