"""Verify timestamped synthetic NUT input without opening media devices."""

import argparse
import json
import os
from pathlib import Path
import shutil
import struct
import io
import re
import subprocess
import tempfile


def record(stream) -> tuple[int, int, bytes]:
    header = stream.read(14)
    if len(header) != 14:
        raise RuntimeError("missing avconv record")
    kind, pts, _, length = struct.unpack("<BQBI", header)
    if kind not in (1, 2) or not 0 < length <= 1_048_576:
        raise RuntimeError("invalid avconv record")
    payload = stream.read(length)
    if len(payload) != length:
        raise RuntimeError("truncated avconv output")
    return kind, pts, payload


def verify_paused_source(command: list[str], ffmpeg: str) -> None:
    # Warm up FFmpeg before inserting a two-second pause in its paced output.
    with tempfile.TemporaryFile() as producer_log, subprocess.Popen([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "testsrc2=size=1920x1080:rate=30",
        "-vf", r"setpts=PTS+if(gte(N\,5)\,60\,0),realtime=limit=5",
        "-frames:v", "9", "-an", "-c:v", "rawvideo", "-pix_fmt", "yuv420p",
        "-threads:v", "1", "-fps_mode", "passthrough", "-enc_time_base", "demux",
        "-f", "nut", "-flush_packets", "1", "pipe:1",
    ], stdout=subprocess.PIPE, stderr=producer_log) as producer:
        try:
            with subprocess.Popen(command, stdin=producer.stdout, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as probe:
                if producer.stdout is None:
                    raise RuntimeError("missing synthetic input pipe")
                producer.stdout.close()
                try:
                    output, errors = probe.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    probe.kill()
                    probe.communicate()
                    raise
                if probe.returncode or producer.wait(timeout=5):
                    producer_log.seek(0)
                    raise RuntimeError((producer_log.read() + errors).decode(errors="replace"))
        finally:
            if producer.poll() is None:
                producer.kill()
    log = errors.decode(errors="replace")
    events: dict[str, dict[int, int]] = {"ingress": {}, "encoded": {}}
    for stage, pts, tick in re.findall(r"SKYBER_HD (ingress|encoded) (\d+) (\d+)", log):
        events[stage][int(pts)] = int(tick)
    stream = io.BytesIO(output)
    if stream.read(8) != b"SKYAVC01" or record(stream)[:2] != (1, 0):
        raise RuntimeError("invalid avconv stream header")
    expected = [1, 33_334, 66_668, 100_001, 133_334,
                2_166_668, 2_200_001, 2_233_334, 2_266_668]
    if [record(stream)[:2] for _ in expected] != [(2, pts) for pts in expected] or stream.read(1):
        raise RuntimeError("irregular PTS changed through avconv")
    before_pause, after_pause = expected[4:6]
    if not events["encoded"][before_pause] < events["ingress"][after_pause]:
        raise RuntimeError(f"avconv held a packet until capture resumed\n{log}")


def verify_overload(command: list[str], fixture: bytes, count: int) -> None:
    result = subprocess.run(command, input=fixture, capture_output=True, timeout=20)
    log = result.stderr.decode(errors="replace")
    counters = re.search(r"SKYBER_HD counts (\d+) (\d+) (\d+) (\d+)", log)
    if result.returncode or counters is None:
        raise RuntimeError(log)
    read, dropped, submitted, encoded = map(int, counters.groups())
    if read != count or dropped == 0 or read != dropped + submitted or submitted != encoded:
        raise RuntimeError(f"unexpected overload counts: {counters.groups()}")


def verify_audio(probe: Path, decoder: Path, ffmpeg: str) -> None:
    too_short = subprocess.run([
        str(probe), "--native-microphone", "unopened-test-device", "1000", "1", "64000", "20",
    ], capture_output=True, timeout=5)
    if too_short.returncode != 64:
        raise RuntimeError("native microphone probe did not reject the unsafe one-second flush case")
    command = [str(probe), "--emit", "--nut-audio", "1", "64000", "20"]
    for silence, gap in ((False, 0), (True, 0), (False, 250_000), (False, 1_620_000)):
        filters = "arealtime"
        if gap:
            # Preserve the source gap on the sample timeline through the encoder.
            filters = rf"asetpts=PTS+gte(N\,19200)*{gap}/1000000/TB,arealtime"
        with subprocess.Popen([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", "sine=frequency=997:sample_rate=48000:samples_per_frame=960",
            "-af", ("volume=0," if silence else "") + filters, "-frames:a", "50",
            "-c:a", "pcm_f32le", "-f", "nut", "-flush_packets", "1", "pipe:1",
        ], stdout=subprocess.PIPE) as producer:
            with subprocess.Popen(command, stdin=producer.stdout, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as encoder:
                if producer.stdout is None:
                    raise RuntimeError("missing synthetic PCM pipe")
                producer.stdout.close()
                try:
                    data, diagnostics = encoder.communicate(timeout=15)
                finally:
                    if encoder.poll() is None:
                        encoder.kill()
                    if producer.poll() is None and encoder.returncode:
                        producer.kill()
                if encoder.returncode or producer.wait(timeout=5):
                    raise RuntimeError(diagnostics.decode(errors="replace"))
        log = diagnostics.decode(errors="replace")
        counters = re.search(r"SKYBER_AUDIO counts (.+)", log)
        if not counters:
            raise RuntimeError(log)
        samples, silent_samples, gaps, count, max_gap = map(
            int, counters[1].split()[:5])
        if (samples != 48_000 or (silent_samples == samples) != silence or count != 51
                or gaps != int(bool(gap))
                or max_gap != gap * 48_000 // 1_000_000):
            raise RuntimeError(f"unexpected audio counts: {counters[1]}")
        stream = io.BytesIO(data)
        if stream.read(8) != b"SKYAVC01":
            raise RuntimeError("missing Opus record stream signature")
        kind, pts, config = record(stream)
        if (kind, pts, config[:10]) != (1, 0, b"OpusHead\x01\x01"):
            raise RuntimeError("invalid mono OpusHead")
        pre_skip, = struct.unpack_from("<H", config, 10)
        packet_pts = [record(stream)[1] for _ in range(count)]
        # The last packet across the discontinuity starts with libopus lookahead
        # from before the gap. The next coded packet reflects the full PTS jump.
        expected = [index * 20_000 + 1 + (gap if index > 20 else 0)
                    for index in range(count)]
        if packet_pts != expected or stream.read(1):
            raise RuntimeError(f"Opus timestamps differ from capture timeline: {packet_pts}")
        decoded = subprocess.run([str(decoder), "--opus"], input=data, capture_output=True, timeout=10)
        if decoded.returncode:
            raise RuntimeError(decoded.stderr.decode(errors="replace"))
        summary = json.loads(decoded.stdout)
        expected_samples = count * 960 - pre_skip
        if summary["packets"] != count or summary["decoded_samples"] != expected_samples:
            raise RuntimeError(f"unexpected decoded sample count: {summary}")
        # The unpadded S16/float PCM duration excludes the decoded end padding,
        # which is not carried in the Kymux packet header.
        if not 0 <= expected_samples - samples < 960:
            raise RuntimeError("unexpected Opus end padding")

    # An oversized local PCM packet must fail explicitly. It must never take the
    # video replacement path or consume more than the audio queue budget.
    oversized = subprocess.check_output([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
        "-i", "sine=sample_rate=48000:samples_per_frame=9600", "-frames:a", "1",
        "-c:a", "pcm_f32le", "-f", "nut", "pipe:1",
    ], timeout=10)
    result = subprocess.run(command, input=oversized, capture_output=True, timeout=10)
    if result.returncode != 2 or b"reading NUT input" not in result.stderr:
        raise RuntimeError("probe accepted an oversized PCM packet or failed unexpectedly")
    print("Opus NUT input passed tone, silence, gap, decoded samples and oversized PCM checks.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--rootfs", type=Path, default=Path("build/kyber-rootfs"))
    parser.add_argument("--opus-decoder", type=Path)
    parser.add_argument("--audio-only", action="store_true")
    args = parser.parse_args()
    ffmpeg = shutil.which(args.ffmpeg)
    ffprobe = shutil.which(args.ffprobe)
    if not ffmpeg or (not ffprobe and not args.audio_only):
        raise RuntimeError("FFmpeg and FFprobe must be available")
    rootfs = args.rootfs.resolve(strict=True)
    os.environ["PATH"] = os.pathsep.join((str(rootfs / "bin"), str(rootfs / "lib"),
                                          os.environ["PATH"]))
    if os.name != "nt":
        os.environ["LD_LIBRARY_PATH"] = os.pathsep.join(
            [str(rootfs / "lib"), str(rootfs / "lib/x86_64-linux-gnu"),
             os.environ.get("LD_LIBRARY_PATH", "")]
        ).rstrip(os.pathsep)
    if args.opus_decoder:
        verify_audio(args.probe.resolve(strict=True), args.opus_decoder.resolve(strict=True), ffmpeg)
    if args.audio_only:
        if not args.opus_decoder:
            parser.error("--audio-only requires --opus-decoder")
        return
    command = [str(args.probe.resolve(strict=True)), "--nut-hd", "--emit"]
    verify_paused_source(command, ffmpeg)
    with tempfile.TemporaryDirectory(prefix="skyber-nut-") as temporary:
        fixture_path = Path(temporary) / "irregular.nut"
        with fixture_path.open("wb") as fixture_output:
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                "-i", "testsrc2=size=1920x1080:rate=30", "-vf", r"select=not(eq(n\,1))",
                "-frames:v", "12", "-an", "-c:v", "rawvideo", "-pix_fmt", "yuv420p",
                "-threads:v", "1", "-fps_mode", "passthrough", "-enc_time_base", "demux",
                "-f", "nut", "-flush_packets", "1", "pipe:1",
            ], stdout=fixture_output, check=True, timeout=30)
        packets = json.loads(subprocess.check_output([
            ffprobe, "-v", "error", "-show_packets", "-of", "json", str(fixture_path),
        ], timeout=15))["packets"]
        ends = [int(p["pos"]) + int(p["size"]) for p in packets]
        fixture = fixture_path.read_bytes()
        verify_overload(command, fixture, 12)
        for label, malformed in (
            ("invalid NUT header", b"not a NUT stream"),
            ("truncated first frame", fixture[:ends[0] - 1024]),
            ("truncated second frame", fixture[:ends[1] - 1024]),
        ):
            result = subprocess.run(command, input=malformed, capture_output=True, timeout=20)
            if result.returncode == 0:
                raise RuntimeError(f"probe accepted {label}")
    print("Full HD NUT input passed pause, timestamp, overload, and malformed-input checks.")


if __name__ == "__main__":
    main()
