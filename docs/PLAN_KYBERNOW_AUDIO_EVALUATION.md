# Plan — KyberNow audio evaluation and A/V synchronization

**Status:** Proposed experiment, 2026-12-08. No implementation or hardware acceptance is claimed.
**Skyber baseline:** `8780b8b41bf6120b8a8f4e3b0ff06ee3befde386` on `feat/gate-c1-transport-spike`.
**Reference:** [KyberNow at f946063](https://github.com/MonsieurNours/kybernow/tree/f946063c8156ad1bd324583fb50b7e1fd735ac8c), based on Kyber 0.29.0.
**Related:** [media realignment](PLAN_KYBER_MEDIA_REALIGNMENT.md), [migration evidence/runbook](research/KYBER_MEDIA_MIGRATION.md), [audio continuity](PLAN_A2_AUDIO_CONTINUITY.md), [test policy](TESTING.md).

## Objective and scope

Minimize microphone-to-ear delay in both directions while maintaining intelligible, continuous speech and good synchronization with the remote webcam. The user is satisfied with current video performance: freeze the validated FFmpeg camera capture, avconv video encoding, Kyber video transport and VLC video decode/presentation configuration. Do not replace the camera pipeline, change its codec/profile, add video buffering, change renderers or redesign networking/UI as part of this study. Read-only video timing instrumentation is permitted, provided it does not materially alter performance. Keep screen-share independence and all authentication/transport guarantees. Any necessary production change outside audio needs a separate decision and user approval.

Retain the current upstream audio path as a selectable experimental control. Study KyberNow, test its relevant components in isolation, then compare small audio-only changes in Skyber; do not assume a wholesale port is needed. A separate experimental audio sink is justified only by measurements and remains opt-in until accepted. Prefer upstream fixes and minimal adapters. No WebRTC media substitution.

## 1. Pin and audit before implementation

Record exact Skyber and Kyber SDK/submodule/build revisions, and the KyberNow reference SHA above. Compare patch hunks and source against the actual pinned Skyber SDK, including fixes already present. Document applicability, dependencies, licenses, and tests for each candidate in `docs/research/KYBERNOW_AUDIO_EVALUATION.md` using immutable file/line links. Both repositories carry AGPL-3.0-family licenses; verify individual file notices, native dependencies and redistribution obligations before importing any code. Preserve authorship and attribution; do not copy bundled VB-CABLE or virtual drivers (not needed).

Reference reading:
- [Shared audio engine](https://github.com/MonsieurNours/kybernow/tree/f946063c8156ad1bd324583fb50b7e1fd735ac8c/apps/core/src/audio) (engine, ring, Opus, mixing); [core documentation](https://github.com/MonsieurNours/kybernow/blob/f946063c8156ad1bd324583fb50b7e1fd735ac8c/apps/core/README.en.md).
- [Windows playback/capture implementation and documentation](https://github.com/MonsieurNours/kybernow/tree/f946063c8156ad1bd324583fb50b7e1fd735ac8c/apps/windows); locate the actual WASAPI capture/output files and clock/timing hooks before editing Skyber.
- [Kyber patches](https://github.com/MonsieurNours/kybernow/blob/f946063c8156ad1bd324583fb50b7e1fd735ac8c/docs/kyber-changes.en.md): 0003 txproto WASAPI sample-count/QPC clock; 0004 10 ms Opus lowdelay (distinguish the separate channel-layout patch); 0008 libavconv audio options/metadata; 0009 libavgrab WASAPI clock. Apply only relevant audio hunks with their prerequisites; do not import video/cursor changes.
- [Microphone upstream implementation](https://github.com/MonsieurNours/kybernow/blob/f946063c8156ad1bd324583fb50b7e1fd735ac8c/docs/micro.en.md), `apps/core/src/micro.rs`, `server/micro`, and 0085 uplink patches. This is a different topology (client-to-host virtual mic, reliable stream, 20 ms target/60 ms cap on helper jitter buffer), not the preferred Skyber transport by default. Evaluate timestamp, capture, Opus FEC/PLC and voice-processing ideas separately. No virtual microphone, relay or protocol redesign.
- [Measurement bench](https://github.com/MonsieurNours/kybernow/blob/f946063c8156ad1bd324583fb50b7e1fd735ac8c/docs/banc-de-mesure.en.md): optional user-space network shaping, not a required new dependency.

Distinguish downstream KyberNow playback (documented 8 ms initial adaptive buffer, 4–60 ms range, WASAPI event-driven shared mode, drift correction) from upstream virtual microphone (10 ms Opus voice frames, 32 kbit/s mono, FEC). These are configuration/algorithm descriptions, not acoustic latency measurements. Windows microphone uplink/virtual driver validation is incomplete in reference docs. Determine whether the audio engine actually honors media PTS, how it maps to the device clock, its startup, rebuffer, underrun and catch-up behavior, and whether a shared video clock is available. Do not assume remote-desktop A/V synchronization is appropriate for symmetric calls.

## 2. Establish an instrumented control (no audio behavior changes)

Start from the current `crates/skyber-media-kyber/src/bin/a1_peer/upstream_audio.rs`, the native avgrab/avconv probes, Kymux/KyCom receiver, VLC player and `scripts/test-a1.py` / `scripts/test-a2.py`. Use existing typed profile configuration (48 kHz, mono, default 20 ms, 64 kbit/s) and record actual negotiated reliability mode and VLC buffer. Preserve previous reliable and unreliable experiments; address explicit end-of-media/teardown for unreliable trials independently of latency.

Existing native Windows five-minute evidence: 9.16 ms median / 17.41 ms p95 capture-block-to-KyCom handoff, all 15,001 packets delivered, 50 ms VLC configured buffer; backward/irregular timestamps and missing render/underrun telemetry remain issues. The prior audible lag on VirtualBox was not quantified. These are not end-to-end delay results. Do not treat successful packet delivery, VLC lifecycle, configured cache or quiet microphone runs as proof of latency or continuity.

Instrument on a common monotonic clock per host (QPC on Windows or validated equivalent), with explicit mapping from capture device sample positions and camera timestamps:
- capture timestamp/first sample and callback arrival; PCM assembly/resampling; Opus input/output and encoder look-ahead/pre-skip; pipe wait; handoff/send; receive; decode; jitter buffer occupancy, target and actual delay; output callback time, queued frames, device clock/position, measured or reported endpoint latency and underruns; estimated presentation of the corresponding sample.
- Video: existing capture PTS and actual presentation timestamp/callback or externally observed presentation; document whether VLC callback means decode, submission or actual display. Do not substitute callback time for photons.
- Track IDs, sequence/PTS, timebase, common epoch, capture clock discontinuities, sample counts, packet losses, late drops, PLC/FEC use, restarts and source/sink clock drift (ppm). Keep bounded logs/histograms and record raw short traces; no speech recordings by default.
- On one Windows host use the same OS clock across the two independent peers; on different hosts estimate offset and uncertainty with repeated exchanges and drift checks, or use external common-clock measurements. Never subtract independent monotonic epochs. Record calibration and confidence limits.

### Ground truth and A/V offset

Use repeated time-coded impulses/chirps (not only a steady tone) plus paired visual flashes from a common stimulus; generate synthetic synchronized PTS for automated regression, then perform real device tests with paired light/sound events and an independent recorder. For physical audio, record reference stimulus and remote speaker/headphone output on a common clock (e.g. two-channel recording with a safe acoustic/electrical setup, or high-speed A/V recording with calibrated recorder A/V offset). Correlate impulses and report the microphone-to-ear delay including actual device buffering. Measure source/output geometry and calibration, keep levels safe; use wired headphones for normal duplex tests to prevent feedback. WASAPI loopback is useful for software/device-queue diagnostics but is not physical acoustic ground truth.

Define signed offset **S = t_audio_out - t_video_out** for an event whose source audio and video occurred together (correct known source offset/measurement bias). Positive means audio is late; negative means audio leads. Also report separate source-to-audio-output and source-to-video-display latencies. For synthetic events use common source timestamp; for real tests use paired recorded source/output signals, or two independent calibrated measurements with a common clock. A recorder at 30 fps cannot establish sub-frame precision; use higher-rate measurements where feasible and report quantization/uncertainty. Repeat at least 100 matched events per profile, excluding and counting startup/discontinuities separately; report signed median, p05/p95, absolute p95 and drift over time. Do not hide lost/unmatched events by analyzing only successful events.

## 3. Controlled experiments (one change at a time)

Use the same native Windows devices, output endpoint, video workload, network path, source and bitrate unless that variable is explicitly under test. Record versions, sample format, actual WASAPI engine period/buffer and endpoint (wired vs Bluetooth), and repeat each clean condition at least three times. Start with 30–60 s screening runs, then 5 min and 15 min soak for finalists.

| Experiment | Candidate | Decision/evidence |
| --- | --- | --- |
| A | Current avgrab/avconv → Kymux → VLC, 20 ms, current buffering | Instrumented control, both directions, reliable and supported unreliable separately |
| B | Capture sample-count clock with QPC/device-position alignment; discontinuity and silent-buffer handling from 0003/0009 if missing | Confirm no backward PTS, no drift or discontinuity hidden by timestamp smoothing; test PulseAudio separately |
| C | 10 ms vs 20 ms Opus; lowdelay CELT vs VOIP/application defaults; fixed bitrate for cadence comparison | Measure actual look-ahead, declared frame size (480 vs 960 at 48 kHz), quality/intelligibility, CPU and packet overhead; do not assume VOIP FEC works in CELT-only mode |
| D | Tune VLC using supported pinned APIs and documented minimums, without changing video settings or shared player behavior | Measure actual output queue and glitches; reject if shared VLC timing regresses video |
| E | Isolated KyberNow-style libopus receive engine plus event-driven WASAPI shared output, with bounded adaptive buffer | Compare to D; start with documented 8 ms / 4–60 ms reference settings, then sweep stable targets (e.g. 4, 8, 12, 20, 40 ms) within device capability; measure real latency and underruns |
| F | Reliable, Unreliable, UnreliableFec only where exact pinned APIs support them, with codec FEC/PLC and jitter-buffer choices explicit | Compare clean and impaired runs; account for retransmission stalls vs loss and extra packet/frame look-ahead |
| G | Minimal A/V audio scheduling and clock correction, only after fastest stable audio path chosen | Correct audio drift using bounded smooth resampling; target source PTS relative to actual video timing; add only justified bounded audio delay for early audio |

For E, first run a standalone synthetic harness on Windows with deterministic Opus packets and fake output clock, then the actual endpoint, then attach via the existing authenticated Skyber receive path; maintain independent video VLC player unchanged. No double audio playback or silent backend fallback. Avoid blocking/allocating on real-time callbacks, use bounded preallocated queues and explicit thread ownership; handle sample-rate conversion, mute, device unplug, discontinuity, reconnect, shutdown and cancellation. If a smaller VLC-only fix meets the targets, prefer it over an extra engine. For low-latency output compare supported WASAPI shared periods and (optional) exclusive mode only as an explicit experiment; never force exclusive mode for normal calls.

### Synchronization policy

Do not synchronize by blindly increasing both buffers. Audio should be as early as possible while remaining acceptably aligned with the existing video. Map remote microphone and webcam capture timestamps to a common sender media timeline, estimate receiver clock relation, and use actual audio endpoint position/output scheduling; preserve codec priming and timebase metadata. Verify camera timestamps are comparable rather than assuming independent graphs share an origin. Track gradual drift separately from startup/reset offsets. Use bounded, slow rate correction with reported ratio; test 50–200 ppm mismatches and timestamp resets. Conceal loss or drop stale audio with explicit accounting rather than allowing seconds of backlog. A delayed audio path cannot be repaired by adding more audio buffering; identify and remove the source of delay. If meeting sync would require delaying video or altering its renderer, stop and present the tradeoff for approval. Don't freeze audio to video during video loss/pause; reset association cleanly on track restart. Screen sharing does not become the lip-sync master.

## 4. Tests on available hardware, then physical LAN

**Now — one Windows 11 PC:** two independent native Skyber peer processes, separate identities/ports/logs. Use C922 camera + its mic and built-in 720p camera + built-in mic (select explicit device IDs); verify both enumerate and open concurrently, use synthetic sources when sharing fails and label that result. Run both one-way directions and simultaneous duplex, first audio-only, then with the unchanged camera workload and simultaneous screen share where already supported. Compare wired output endpoints/headphones where available; if only one physical output, don't claim independent listening or real two-person echo testing. Conduct controlled common-clock A/V stimulus measurements. Test acoustic coupling only with safe levels/feedback controls; full AEC verification requires separate endpoints. WSL may build Linux components and run synthetic/network tests; WSL/VirtualBox audio forwarding is not the Windows latency baseline and cannot establish native physical Linux latency.

**Deterministic tests:** sample-count and QPC alignment; discontinuities, silent input, drift/wrap/reset; 10/20 ms codec pre-skip and flush; out-of-order/duplicate/late packets, loss bursts, FEC/PLC, queue bounds, stale-drop reasons, underrun/recovery, cancellation and repeated reconnect; video remains independent. Add a synthetic A/V marker test and verify common-clock offset calculation. Run relevant existing fast checks and A1 synthetic tests per repository policy; opt-in hardware/soak only.

**Network screening:** native localhost clean; controlled RTT 20/50/100 ms, jitter 5/15/30 ms, loss 0.5/1/3%, burst loss, constrained bandwidth with simultaneous unchanged video; record shaping seed and directional parameters. Use existing fault injector or audited reference shaper where compatible; keep actual protocol and direct/relay path explicit. Test direct LAN and existing relay separately once hardware is available; no change to video/network architecture.

**Later — second physical host:** repeat finalists on genuine LAN, both directions and duplex, then direct Internet/relay per existing gates. Use independent microphones and wired headphones, calibrated external ground truth, real conversation and sustained speech/quiet transitions, 15-minute drift/continuity, mute/device change, reconnect and echo/noise handling. If the second host is Windows 8.1, verify compatibility first (KyberNow Windows Link officially targets Windows 10 22H2/11); do not introduce legacy support or claim a native Linux gate pass from it. Keep native Linux physical acceptance open.

## 5. Provisional acceptance and selection

These are proposed engineering goals, not measured results or guarantees. Revise only with a documented baseline and user agreement. Favor lowest actual microphone-to-ear latency among candidates meeting continuity and sync constraints; do not select by buffer configuration alone.

| Metric | Clean local / favorable physical LAN target |
| --- | --- |
| Physical microphone-to-ear latency | median <= 50 ms, p95 <= 100 ms (existing migration targets); report p99/max too; aim lower where measured stable |
| A/V signed offset | median within ±20 ms; absolute p95 <= 40 ms, subject to calibrated measurement resolution; report leads and lags separately |
| Drift | no sustained offset trend; change of windowed median <= 10 ms over 15 min after warm-up; report clock uncertainty |
| Audio continuity | no unexplained lost samples/blocks; no audible interruptions or unexpected underruns on clean runs after warm-up; account for every intentional drop, PLC/FEC and gap |
| Impaired conditions | bounded latency and queues, no accumulating backlog; report delay/loss tradeoff and speech quality per profile, graceful recovery after impairment; no universal WAN latency claim |
| Existing video | same configuration, resolution/fps and codec; compare video p50/p95 glass-to-glass or like-for-like stage metrics, frame drops, CPU/GPU and quality against repeated control; investigate any reproducible regression (provisional p95 guardrail +5 ms or +10%, whichever is larger), no user-visible regression |
| Lifecycle | independent camera/screen/audio track start/stop, mute, teardown/reconnect pass; no feedback, leaked resources or silent fallback |

For impaired tests do not promise zero packet loss. Use speech listening and matched waveform checks (avoid recording private calls), report intelligibility, artifacts and echo separately; never mask excessive delay with buffering or count silence as missing capture. Report device output latency as estimated unless physically measured. Show both directions individually, not only pooled medians. If uncertainty exceeds a target, mark it unverified rather than pass.

## 6. Deliverables and decision gates

1. **Audit:** pinned source links, exact API/patch applicability, clock and buffer diagrams, license/dependency inventory. No production code change.
2. **Control:** instrumented reproducible baseline, raw CSV/JSON traces plus summaries, acoustic and A/V measurement calibration, explicit unavailable metrics.
3. **Comparative trials:** separate commits for each viable audio-only change; opt-in backend/profile switch for A/B, deterministic regression tests; preserve current default. Report failed/abandoned variants as well as winners.
4. **Single-machine proof:** repeat clean and impaired duplex with unchanged video, document timing/quality, and mark physical evidence limitations. Provide exact commands, device IDs (non-sensitive), versions and results.
5. **Physical LAN proof and decision:** report measured medians/tails, signed A/V offset, drift, continuity, resource cost and video comparison; select smallest winning implementation, propose an ADR if changing playback architecture. No promotion or legacy removal until user reviews evidence. If no candidate meets latency/sync together, show Pareto alternatives and blockers instead of changing video.
