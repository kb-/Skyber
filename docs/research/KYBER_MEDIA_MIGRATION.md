# Upstream Kyber media migration

The selected path is timestamped capture → pinned Kyber avconv → Kymux → KyCom → Kyber VLC. The SDK pin is `ebca32a08f6488ea23750943ded52119efd584d6`. The component pins and licensing evidence are in the [upstream comparison](KYBER_MEDIA_UPSTREAM_COMPARISON.md). Live trials follow the [Gate C-1 parser exposure policy](../ADR/GATE_C_1_INTERNET_CALLING_MVP.md).

## Component inventory and cutover

| Existing component | Dependency and disposition |
| --- | --- |
| Media Foundation → avconv webcam bridge | Removed from the upstream Windows trial, including the NUT probe's old fixed-size webcam record input and the harness capture selector. The DirectShow/FFmpeg path is the camera entry point for the upstream trial. |
| `native/a2/windows_capture_probe.cpp` and `windows_screen_capture.cpp` | The separate legacy A2 build still uses Media Foundation camera/microphone entry points and the Windows Graphics Capture picker. Keep the picker and consent/cancellation coverage when routing screen frames into avconv. Delete the camera and microphone helper paths with the Windows A2 cutover. |
| `scripts/ubuntu-capture.py` | Supplies the existing A2 V4L2 camera, PulseAudio microphone and ScreenCast portal/PipeWire stream. The new FFmpeg PulseAudio adapter covers microphone input after native Linux acceptance. Migrate V4L2 and retain portal consent and stream cleanup when replacing the rest. |
| `native/a1/codec.c`, `src/native.rs` and the media crate link script | Custom Opus/H.264 code, still linked by the shared proof binary and used by legacy lanes. Delete with the migrated synthetic A/V and screen regressions. The new Opus path instantiates the pinned avconv encoder directly. |
| `native/a2/windows_playback.cpp` and `scripts/ubuntu-playback.py` | WinMM/GDI and GStreamer/GTK output used by A2 playback. Retire the audio portions after live VLC audio validation and the video portions after camera and screen VLC validation on each platform. |
| `native/kyber/avconv_packet_decode_probe.c` | Pinned avconv decoder used for test evidence. Its Opus sample count check is independent of VLC playback. Retire the separate H.264 comparison once the VLC-based synthetic checks cover display and frame counts. |
| `scripts/test-a1.py`, the A2 harnesses and the Gate A1 workflow | The A1 harness now exercises upstream audio on Windows and Linux. Move remaining fixtures and assertions for bidirectional media, track maps, independent screen stop, timing and continuity, hang-up and reconnect before retiring the legacy lanes and their build instructions. |
| Gate C-0/C-1 signaling, authentication, ICE, QUIC relay and protocol negotiation | Independent of the codec and playback migration. Keep their regression tests and the controlled media exposure policy. |

## Audio trial

Both peers select the same 48 kHz Opus profile. The initial profile is mono, 64 kbit/s, 20 ms. The harness accepts one or two channels, 16–128 kbit/s, and 10/20/40 ms frame sizes. Select a named physical input for live capture using the pinned Kyber microphone-provider enumeration (`--list-microphones`). Windows uses Kyber's WASAPI provider; Linux uses its PulseAudio provider, including PipeWire's PulseAudio interface. The harness requires one live sender on localhost.

Physical microphone capture now uses the pinned `libavgrab` WASAPI provider on Windows or PulseAudio provider on Linux. The exact named microphone is opened as an upstream capture node, its frames pass through Kyber's `aresample` filter graph to 48 kHz/profile channels, then directly into the pinned Opus encoder. Capture PTS uses Kyber's zero-origin monotonic epoch. The capture callback records PTS continuity, frame coverage, signal level and arrival timing. No Skyber PCM FIFO, FFmpeg process, PCM pipe or NUT demuxer is in this physical path.

FFmpeg→NUT remains only as a synthetic tone/silence fixture. It submits each demuxed PCM frame directly from the avconv source worker; its OS-managed pipe and 65,536-byte AVIO allocation are test-fixture buffers. The physical path retains upstream capture/provider buffering and Kyber's avconv graph/codec/transport queues. In particular, the Opus graph keeps Kyber's native one-second sync-queue setting from `kyavservice`; that upstream setting is retained as the reference configuration and its latency contribution still needs measurement. The receive adapter forwards each packet inline to KyCom; VLC and operating-system playback buffers remain upstream. There is no additional Skyber-owned audio media queue. The video source's bounded latest-frame slot and configured avconv encoder/sink queues are separate and unchanged.

Windows PowerShell, with the pinned SDK staged as described in the [Full HD baseline](FFPLAY_C922_1080P30_BASELINE.md):

```powershell
./scripts/build-kyber-avconv-frame-probe.ps1
py -3 scripts/test-a1-nut-source.py target/a2-2/win/skyber-avconv-frame-probe.exe --opus-decoder target/a2-2/win/skyber-avconv-packet-decode-probe.exe
py -3 scripts/test-a1.py target/a2-2/win/skyber-a1-vlc-peer.exe --audio-source tone --audio-duration 3
py -3 scripts/test-a1.py target/a2-2/win/skyber-a1-vlc-peer.exe --audio-source silence --audio-direction both --audio-duration 3
```

For a live trial, connect headphones and select them as the Windows playback output. List inputs with `target/a2-2/win/skyber-avconv-frame-probe.exe --list-microphones`, then pass the exact selected microphone name to `--audio-source microphone --microphone NAME`; physical capture does not require `--ffmpeg`. Capture duration begins with the first source frame and a separate 10-second startup timeout rejects devices that never produce a frame. Native microphone runs require at least two seconds: a one-second hardware run ended with a partial upstream Opus sync-queue frame and encoder flush error; two-second, five-second, and five-minute sample-count runs completed. The sender stops at the requested 48 kHz sample count and fails if source capture stalls for 100 ms. Use Windows Performance Recorder's Audio profile to measure output glitches. Confirm the device reopens after the test.

Linux capture uses the existing `aresample` stage with `async=100` to reconcile PulseAudio sample timing with Kyber's callback arrival timestamps. Soft compensation can adjust at most 100 samples per second at 48 kHz. The capture hook still measures original timestamps before resampling, so burst timing and stalls remain visible. No application queue is needed.

Linux launcher for a machine with the upstream SDK build dependencies, FFmpeg, and a working PulseAudio or PipeWire session:

On Ubuntu 26.04, install the system prerequisites from the desktop administrator account. The native SDK build also uses XRandR, V4L2, Bison, Flex and an external Lua 5.4 bytecode compiler:

```bash
sudo apt install --no-install-recommends \
  build-essential pkgconf meson ninja-build cmake nasm \
  clang libclang-dev libssl-dev python3-jinja2 ffmpeg pulseaudio-utils \
  libpulse-dev libasound2-dev libegl-dev libgles-dev libvdpau-dev \
  libdrm-dev libva-dev libwayland-dev wayland-protocols libx11-dev \
  libx11-xcb-dev libxcb1-dev libxkbcommon-dev libcap-dev libxrandr-dev \
  libxcb-randr0-dev libxcb-shm0-dev libxcb-shape0-dev libxcb-xfixes0-dev \
  libv4l-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev \
  bison flex lua5.4
```

```bash
cargo +1.96.0 install cargo-c --version 0.10.25 --locked
bash scripts/build-kyber-media-linux.sh build/kyber-media-linux
python3 scripts/test-a1.py target/a2/linux/skyber-a1-vlc-peer \
  --kyber-rootfs build/kyber-media-linux/rootfs --audio-source tone --audio-duration 3
```

The shared peer still requires the staged transitional A2 library. The launcher reuses the pinned source/build cache. Audio reports use local media PTS and stage clocks. The player exposes video frame callbacks and audio lifecycle events. The isolated avconv decode test counts decoded Opus sample frames, including final padding after codec pre-skip. The audio summary reports VLC decoded samples and device underruns as unavailable until render telemetry is collected.

For incremental builds on WSL, clone Skyber under the Linux home directory and build with Ubuntu 26.04. Its GStreamer 1.28 provides `gst_message_get_details`, which the pinned capture library uses. Ubuntu 24.04 can build the GCC 13 transitional codec, which can then be staged next to the peer in the 26.04 checkout. To reuse an existing Linux SDK, verify its source revision matches the pin above and copy the install prefix into WSL. If it moves, update its pkg-config files to point to the new prefix before building:

```bash
bash scripts/build-kyber-media-linux.sh ~/.cache/skyber-gate-c1-peer \
  target/a2/linux /path/to/pinned-sdk/rootfs
```

The third argument skips the SDK checkout and native build. Transfer the peer, both avconv probes and `libskyber_a1_codecs.so` to the same directory on the Ubuntu guest. Run the audio harness with `--kyber-rootfs` pointing to the matching SDK already installed on the guest.

For a controlled LAN trial, stage one direction with `scripts/test-a2.py prepare --bind-address PRIVATE_IP --port 34829 --upstream-audio listener`. Use `initiator` for Linux → Windows and `both` for simultaneous audio when Windows is the listener. Transfer only the initiator's case directory to its host. Run `scripts/test-a2.py run PEER CASE --kyber-rootfs PINNED_ROOTFS` on both hosts, listener first. On a sending host, add `--microphone NAME` for live capture with headphones present on both ends. Without a microphone argument, that role sends a synthetic tone. Collect both result directories under the same run ID and run `scripts/test-a2.py verify RUN_DIRECTORY`. The verifier compares exact packet PTS and counts. Use synchronized clock measurements or an external signal for one-way latency across machines.

Use `--audio-protocol unreliable` during preparation for an explicit Kyber `AudioProtocol::Unreliable` trial. Both peers need the updated harness peer binary. Their `SKYBER_AUDIO protocol` lines record the selected outbound and inbound modes. The default remains reliable through `Auto`. The unreliable trial still needs an explicit end-of-media signal for clean teardown.

## Evidence and remaining gates

- Windows authenticated loopback tone, 3 seconds. The source produced 144,000 PCM sample frames with zero timestamp discontinuities. All 151 encoded packets reached KyCom. VLC reported playback start and stop. Peak raw queue depth was 1,920 samples and capture-pipe ingress to avconv output was 0.59 ms p95 over 150 matching timestamps.
- Windows bidirectional synthetic silence, 3 seconds. Both peers captured 144,000 zero samples and received every one of the opposite peer's 151 Opus packets. Both VLC players reported playback start and stop. The native synthetic tests verified a deliberate 250 ms input gap, Opus pre-skip and decoded sample counts, malformed/oversized input failure, and Full HD video timestamp, overload and pause behavior.
- Historical Windows live C922 microphone to a selected headset, 8 seconds, using FFmpeg/NUT capture. It delivered 383,664 samples for 99.9125% coverage and all 400 Opus packets reached KyCom. These figures do not measure the current native WASAPI input.
- Historical Windows five-minute run using the superseded FFmpeg/NUT microphone source. It captured **14,399,664 samples (99.9977% coverage)** and all **15,000 packets** reached KyCom. These measurements describe the retired physical-capture adapter and are not evidence for the current WASAPI path.
- Windows native WASAPI microphone through authenticated localhost Kymux, KyCom and Kyber VLC, 5 seconds. It captured **240,480 sample frames (100.2%)**, delivered and received **251/251 Opus packets**, reported VLC playback start/stop, and reported no transport-missing samples. Capture-block-to-KyCom handoff measured **9.10 ms median / 17.26 ms P95**. The maximum source arrival gap was 16.57 ms. About 81% of the captured frames were near-silent; no speech stimulus was used. VLC's output buffer is configured at 50 ms, but no per-audio-render timestamp or device underrun counter is exposed, so acoustic latency is not measured.
- Windows native WASAPI microphone through authenticated localhost Kymux, KyCom and Kyber VLC, 5-minute continuity run. It captured **14,400,480 sample frames (100.003%)**, delivered and received **15,001/15,001 Opus packets**, reported VLC playback start/stop, and reported no transport-missing samples. Maximum source arrival gap was **26.72 ms** and maximum PTS interval delta **803 samples (16.73 ms)**; 18,937 frame-boundary deviations exceeded the 2 ms diagnostic threshold. Capture-block-to-KyCom handoff measured **9.16 ms median / 17.41 ms P95**, with a 26.13 ms maximum. Sampled peak working sets were 17.4 MiB (sender), 41.3 MiB (receiver) and 47.7 MiB (avconv); sampled cumulative CPU times were 688 ms, 2,453 ms and 2,750 ms respectively. About 98% of captured sample frames were near-silent. VLC output underruns and end-to-end acoustic latency were unavailable; this validates sustained capture, encoder, transport and player lifecycle, not the 50 ms median / 100 ms P95 acoustic target.
- An earlier five-minute run using wall-clock stop timing ended one Opus frame short and failed during upstream encoder flush. The final sample-count-based stop captured 480 extra samples (10 ms) to reach a clean frame boundary and completed without encoder failure.
- The five-minute process samples reported peak working sets of 35.9 MiB for FFmpeg, 8.6 MiB for avconv, 36.9 MiB for the sending peer, and 46.7 MiB for the receiving peer. The last sampled cumulative CPU times were 391 ms, 109 ms, 31 ms, and 47 ms respectively.
- The LAN runner passed a three-second bidirectional synthetic trial between two Windows processes bound to the same host's private interface. Certificate, token, continuity, packet and PTS checks passed.
- Windows Audio ETW was unavailable. WPR returned `0xc5585011` while enabling system performance profiling, so device underruns remain unmeasured.
- Ubuntu 26.04 built pinned FFmpeg and avconv. Both native Linux probes built against that prefix. The standalone Opus input suite passed tone, silence, timestamp gaps, decoded sample counts and oversized PCM rejection.
- Ubuntu 26.04 also built the pinned VLC libraries and linked the native Skyber peer. In the three-second authenticated synthetic loopback, capture delivered 144,000 PCM samples with no timestamp discontinuities, and all 151 Opus packets reached KyCom. A dedicated 48 kHz PipeWire sink monitor detected 2.7 seconds of the expected 997 Hz tone. The temporary sink was removed after the run. This verifies software playback through VLC and PipeWire.
- Skyber `3ae296f` and both native probes built in the Ubuntu 26.04 WSL Linux-home checkout against a copy of the VirtualBox guest's matching pinned SDK. The transferred binaries passed SHA-256 verification. On the guest, the three-second authenticated bidirectional silence trial delivered all 151 Opus packets in each direction, with 144,000 PCM sample frames per sender and no reported missing samples at VLC. This verifies the build and transfer workflow and synthetic playback lifecycle.
- On the same guest, Kyber's native PulseAudio provider received a 997 Hz tone from a temporary PipeWire virtual microphone. Before enabling resampler compensation, clustered callbacks produced overlapping input timestamps and Opus rejected or failed to flush packets. With compensation, the three-second and 60-second native capture trials passed. The 60-second run captured all 2,880,000 sample frames and delivered all 3,001 Opus packets. The maximum capture arrival gap was 42.5 ms, VLC reported zero missing samples, and Opus logged no backward timestamps. These results cover virtual capture and transport. Physical microphone continuity and acoustic latency remain to be measured.
- The three-second authenticated Windows and Ubuntu LAN trials passed in both one-way directions and with simultaneous send and receive. Each sending track delivered all 151 Opus packets with identical sent and received timestamps. Both platforms reported VLC start and stop when receiving. The Ubuntu test account had only a virtual PipeWire sink. Physical headphone output and live bidirectional audio remain open.
- Historical Windows headset microphone to Ubuntu VLC over the authenticated LAN, 25-second trial. The user heard playback on Ubuntu and reported noticeable lag. The Ubuntu sink monitor measured mean volume of -45.2 dB and peak volume of -10.5 dB. Ubuntu output volume was left unchanged. Windows captured 1,122,161 sample frames, with a maximum capture gap of 77,760 samples (1.62 seconds), and avconv emitted 1,168 Opus packets before the Kyber Opus graph failed while flushing with `Invalid argument`. The receiving peer reported missing peer completion. The run did not pass continuity or completion checks. End-to-end latency was not instrumented, so the perceived lag has no numeric measurement.
- Live bidirectional audio gates the combined A/V work. Linux V4L2, independent screen-share migration, A/V timing measurements, and retirement of the remaining A1/A2 binaries and workflows are still open.
- In a 30-second Windows native WASAPI → Ubuntu onboard-output LAN trial with reliable transport, the receiver started playback and received all 1,501 Opus packets. The user heard less delay than with the earlier FFmpeg capture. The same device path with both peers confirming `Unreliable` produced audible playback, but the user reported the same delay as the native reliable run. The unreliable sender produced 1,502 packets and logged 181 backward timestamp warnings. The receiver timed out waiting for audio after playback and the sender timed out completing the run, so there is no final receive packet tally. Neither trial measured acoustic latency.
- A five-minute VirtualBox virtual microphone run stalled after about 54 seconds. The live capture branch originally overwrote the stall error with the result of a second drain. It now preserves the native capture result. This reporting fix compiled in WSL and still needs a targeted stall retest.
