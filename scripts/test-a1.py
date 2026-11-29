"""Run the opt-in Gate A1 proof on a Windows host with a staged codec DLL."""

import argparse
from bisect import bisect_left
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
from itertools import accumulate
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time


ROLES = ("listener", "initiator")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", 0))
        return int(udp.getsockname()[1])


def await_marker(marker: Path, peer: subprocess.Popen[bytes], deadline: float) -> None:
    while not marker.exists():
        require(peer.poll() is None,
                f"peer exited before writing {marker.name} (exit={peer.returncode})")
        require(time.monotonic() < deadline, f"deadline waiting for {marker.name}")
        time.sleep(0.025)


def read_result(output: Path, role: str) -> dict:
    return json.loads((output / f"{role}.stdout").read_text(encoding="utf-8"))


def process_cpu_ms(pid: int) -> float:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        created, exited, system, user = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(
            process, *(ctypes.byref(value) for value in (created, exited, system, user))
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        ticks = sum((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (system, user))
        return ticks / 10_000
    finally:
        kernel.CloseHandle(process)


def process_resource_sample(pid: int) -> tuple[int, int, int]:
    """Return process CPU microseconds, resident bytes, and peak resident bytes."""
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
            ctypes.POINTER(wintypes.FILETIME)
        ] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL

        class ProcessMemoryCountersEx(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCountersEx), wintypes.DWORD
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        process = kernel.OpenProcess(0x1000 | 0x0010, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            created, exited, system, user = [wintypes.FILETIME() for _ in range(4)]
            if not kernel.GetProcessTimes(
                process, *(ctypes.byref(value) for value in (created, exited, system, user))
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            ticks = sum((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (system, user))
            counters = ProcessMemoryCountersEx()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                raise ctypes.WinError(ctypes.get_last_error())
            return ticks // 10, counters.WorkingSetSize, counters.PeakWorkingSetSize
        finally:
            kernel.CloseHandle(process)

    stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    fields = stat[stat.rfind(")") + 2:].split()
    ticks = int(fields[11]) + int(fields[12])  # utime and stime, fields 14 and 15.
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    status = Path(f"/proc/{pid}/status").read_text(encoding="ascii")
    memory = {line.split(":", 1)[0]: int(line.split()[1]) * 1024
              for line in status.splitlines()
              if line.startswith(("VmRSS:", "VmHWM:"))}
    return ticks * 1_000_000 // ticks_per_second, memory["VmRSS"], memory["VmHWM"]


class WindowsPeerJob:
    """Release camera descendants even if the runner has to terminate a peer."""

    def __init__(self) -> None:
        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("per_process_user_time", ctypes.c_int64),
                ("per_job_user_time", ctypes.c_int64),
                ("flags", wintypes.DWORD),
                ("minimum_working_set", ctypes.c_size_t),
                ("maximum_working_set", ctypes.c_size_t),
                ("active_process_limit", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority_class", wintypes.DWORD),
                ("scheduling_class", wintypes.DWORD),
            ]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
            ]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self.kernel.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not self.kernel.SetInformationJobObject(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def assign(self, pid: int) -> None:
        process = self.kernel.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.kernel.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.kernel.CloseHandle(process)

    def close(self) -> None:
        self.kernel.CloseHandle(self.handle)


class GpuEngineCounter:
    """Read the busiest GPU engine instance for each monitored process."""

    def __init__(self) -> None:
        self.pdh = ctypes.WinDLL("pdh")
        self.query = wintypes.HANDLE()
        self.counter = wintypes.HANDLE()
        self.pdh.PdhOpenQueryW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE),
        ]
        self.pdh.PdhAddEnglishCounterW.argtypes = [
            wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE),
        ]
        self.pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self.pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        self.pdh.PdhGetFormattedCounterArrayW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        if self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)):
            raise OSError("could not open Windows GPU counters")
        if self.pdh.PdhAddEnglishCounterW(
            self.query, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(self.counter)
        ):
            self.close()
            raise OSError("GPU Engine utilization counter is unavailable")

    def close(self) -> None:
        self.pdh.PdhCloseQuery(self.query)

    def sample(self, pids: dict[str, int]) -> dict[str, float]:
        class CounterItem(ctypes.Structure):
            _fields_ = [
                ("instance", wintypes.LPCWSTR), ("status", wintypes.DWORD),
                ("percent", ctypes.c_double),
            ]

        if self.pdh.PdhCollectQueryData(self.query):
            return {}
        size, count = wintypes.DWORD(), wintypes.DWORD()
        call = self.pdh.PdhGetFormattedCounterArrayW
        fmt = 0x200  # PDH_FMT_DOUBLE
        call(self.counter, fmt, ctypes.byref(size), ctypes.byref(count), None)
        if not 0 < size.value <= 4 * 1024 * 1024:
            return {}
        buffer = ctypes.create_string_buffer(size.value)
        if call(self.counter, fmt, ctypes.byref(size), ctypes.byref(count), buffer):
            return {}
        roles = {pid: role for role, pid in pids.items()}
        samples: dict[str, float] = {}
        for item in (CounterItem * count.value).from_buffer(buffer):
            match = re.match(r"pid_(\d+)_", item.instance or "")
            if match and item.status in (0, 1) and math.isfinite(item.percent):
                role = roles.get(int(match[1]))
                if role is not None:
                    samples[role] = max(samples.get(role, 0), item.percent)
        return samples


HD_CHILD_MARKER = re.compile(rb"^SKYBER_HD child (ffmpeg|avconv) (\d+)\r?$", re.MULTILINE)


def hd_child_pids(log: Path) -> dict[str, int]:
    with log.open("rb") as stream:
        return {name.decode("ascii"): int(pid)
                for name, pid in HD_CHILD_MARKER.findall(stream.read(65_536))}


def monitor_processes(
    processes: dict[str, subprocess.Popen[bytes]], timeout: float, interval: float = 0.5,
    capture_logs: dict[str, Path] | None = None,
    gpu_counter: GpuEngineCounter | None = None,
    gpu_samples: dict[str, list[float]] | None = None,
) -> dict[str, list[dict[str, int]]]:
    """Wait for peer processes while sampling their local CPU and memory use."""
    origin = time.monotonic_ns()
    samples: dict[str, list[dict[str, int]]] = {role: [] for role in processes}
    observed_peak_resident = {role: 0 for role in processes}
    child_pids: dict[str, int] = {}
    next_sample = 0.0
    deadline = time.monotonic() + timeout
    while any(peer.poll() is None for peer in processes.values()):
        elapsed_us = (time.monotonic_ns() - origin) // 1000
        if elapsed_us / 1_000_000 >= next_sample:
            for role, log in (capture_logs or {}).items():
                child_pids.update({f"{role}-{name}" if role else name: pid
                                   for name, pid in hd_child_pids(log).items()})
            pids = {role: peer.pid for role, peer in processes.items() if peer.poll() is None}
            pids.update(child_pids)
            if gpu_counter is not None and gpu_samples is not None:
                for role, percent in gpu_counter.sample(pids).items():
                    gpu_samples.setdefault(role, []).append(percent)
            for role, pid in pids.items():
                try:
                    cpu_us, resident_bytes, peak_resident_bytes = process_resource_sample(pid)
                except (OSError, KeyError, ValueError):
                    continue
                observed_peak_resident[role] = max(
                    observed_peak_resident.get(role, 0), resident_bytes, peak_resident_bytes
                )
                samples.setdefault(role, []).append({
                    "test_runner_timestamp_us": elapsed_us,
                    "process_cpu_us": cpu_us,
                    "resident_bytes": resident_bytes,
                    "peak_resident_bytes": observed_peak_resident[role],
                })
            next_sample += interval
        if time.monotonic() >= deadline:
            active = next(role for role, peer in processes.items() if peer.poll() is None)
            raise subprocess.TimeoutExpired(processes[active].args, timeout)
        time.sleep(0.05)
    return samples


def verify_resource_samples(samples: dict[str, list[dict[str, int]]]) -> None:
    for role in ROLES:
        rows = samples.get(role, [])
        require(bool(rows), f"{role} has no process resource samples")
        require(all(left["test_runner_timestamp_us"] < right["test_runner_timestamp_us"]
                    and left["process_cpu_us"] <= right["process_cpu_us"]
                    and left["peak_resident_bytes"] <= right["peak_resident_bytes"]
                    for left, right in zip(rows, rows[1:])),
                f"{role} process resource samples are not monotonic")
        require(all(row["resident_bytes"] > 0
                    and row["peak_resident_bytes"] >= row["resident_bytes"]
                    and row["process_cpu_us"] >= 0 for row in rows),
                f"{role} process resource sample is invalid")


def verify_timing(row: dict) -> None:
    samples = row.get("timings")
    require(isinstance(samples, list), "missing per-packet timing samples")
    summary = row.get("timing_summary", {})
    require(summary.get("clock_domain") == "peer_monotonic_us_since_media_start",
            "timing clock domain is missing or changed")
    if row["sent_packets"]:
        require(len(samples) == row["sent_packets"], "published timing sample count changed")
        if row.get("encoder_backend") == "kyber-avconv-libx264":
            require(summary["encode_us"]["samples"] == 0
                    and summary["transport_send_us"]["samples"] == row["sent_packets"],
                    "upstream timing must report transport only")
            packet_ids = [sample.get("packet_id_us") for sample in samples]
            require(all(isinstance(value, int) for value in packet_ids)
                    and all(left < right for left, right in zip(packet_ids, packet_ids[1:])),
                    "upstream packet PTS values are not increasing")
            for sample in samples:
                require(all(isinstance(sample.get(name), int) for name in (
                    "transport_send_start_us", "transport_send_end_us")),
                    "upstream packet is missing transport timestamps")
                require(sample["transport_send_start_us"] <= sample["transport_send_end_us"],
                        "upstream transport timestamps are out of order")
            return
        require(summary["encode_us"]["samples"] == row["sent_packets"]
                and summary["transport_send_us"]["samples"] == row["sent_packets"],
                "published stage sample count changed")
        require(summary["encode_queue_depth_max"] <= 2,
                "encoded packet queue exceeded its bound")
        helper_times = [sample.get("capture_helper_timestamp_us") for sample in samples]
        if any(timestamp is not None for timestamp in helper_times):
            require(all(isinstance(timestamp, int) and timestamp >= 0 for timestamp in helper_times),
                    "capture helper timestamp is missing or invalid")
            require(all(left < right for left, right in zip(helper_times, helper_times[1:])),
                    "capture helper timestamps are not increasing")
        for sample in samples:
            require(all(isinstance(sample.get(name), int) for name in (
                "packet_id_us", "source_ready_us", "encode_start_us", "encode_end_us",
                "transport_send_start_us", "transport_send_end_us")),
                "published packet is missing a timing boundary")
            require(sample["source_ready_us"] <= sample["encode_start_us"]
                    <= sample["encode_end_us"]
                    <= sample["transport_send_start_us"]
                    <= sample["transport_send_end_us"],
                    "published timing boundaries are out of order")
    if row["received_packets"]:
        require(len(samples) == row["received_packets"], "received timing sample count changed")
        if row.get("decoder_backend") == "kyber-avconv-h264":
            require(summary["decode_us"]["samples"] == 0,
                    "upstream decoder path must not report unmeasured per-packet decode time")
            require(all(isinstance(sample.get(name), int) for sample in samples
                        for name in ("packet_id_us", "transport_receive_us")),
                    "upstream decoded packet is missing receive timing")
            require(all(left["packet_id_us"] < right["packet_id_us"]
                        for left, right in zip(samples, samples[1:])),
                    "upstream received video PTS values are not increasing")
            require(all(left["transport_receive_us"] <= right["transport_receive_us"]
                        for left, right in zip(samples, samples[1:])),
                    "upstream packet receive timestamps are not increasing")
            return
        require(summary["decode_us"]["samples"] == row["received_packets"],
                "decoded stage sample count changed")
        require(summary["playback_queue_depth_max"] <= 2,
                "playback queue exceeded its bound")
        for sample in samples:
            require(all(isinstance(sample.get(name), int) for name in (
                "packet_id_us", "transport_receive_us", "decode_start_us", "decode_end_us")),
                "received packet is missing a timing boundary")
            require(sample["transport_receive_us"] <= sample["decode_start_us"]
                    <= sample["decode_end_us"],
                    "received timing boundaries are out of order")
        if row.get("playback_bytes", 0):
            presented = [sample for sample in samples
                         if sample.get("playback_submit_start_us") is not None]
            require(bool(presented), "playback has no submission timestamps")
            require(all(sample["playback_submit_start_us"] <= sample["playback_submit_end_us"]
                        for sample in presented), "playback submission timing is out of order")
            require(summary["playback_submit_us"]["samples"] == len(presented),
                    "playback stage sample count changed")


def verify_transport(result: dict) -> None:
    transport = result.get("transport")
    require(isinstance(transport, dict), "missing Kyber transport statistics")
    require(transport.get("clock_domain") == "peer_monotonic_us_since_media_start",
            "transport clock domain is missing or changed")
    samples = transport.get("samples")
    require(isinstance(samples, list) and len(samples) >= 2,
            "transport run has too few counter samples")
    require(all(left["peer_timestamp_us"] < right["peer_timestamp_us"]
                for left, right in zip(samples, samples[1:])),
            "transport sample timestamps are not increasing")
    rtt_values = [sample["rtt_us"] for sample in samples if sample["rtt_us"] is not None]
    require(transport["rtt_us"]["samples"] == len(rtt_values),
            "RTT sample count does not match transport samples")
    loss_values = [sample["lost_packets_total"] for sample in samples
                   if sample["lost_packets_total"] is not None]
    require(all(left <= right for left, right in zip(loss_values, loss_values[1:])),
            "cumulative transport loss counter decreased")
    if loss_values:
        require(transport["lost_packets_total_start"] == loss_values[0]
                and transport["lost_packets_total_end"] == loss_values[-1]
                and transport["lost_packets_delta"] == loss_values[-1] - loss_values[0],
                "transport loss delta does not match cumulative counters")
    dropped = transport.get("protocol_dropped_packets")
    require(dropped is None or isinstance(dropped, int) and dropped >= 0,
            "protocol dropped-packet metric is invalid")


def verify_media(output: Path, profile: str, direction: str, stop_screen: bool, *, lan: bool = False) -> None:
    received = []
    track_names = ["microphone"]
    if profile != "audio":
        track_names.append("camera")
    if profile == "av_with_screen":
        track_names.append("screen")
    for role, other in [ROLES, ROLES[::-1]]:
        rows = read_result(output, role)["tracks"]
        for row in rows:
            verify_timing(row)
        incoming = {row["track"]: row for row in rows if row["received_packets"]}
        outgoing = {row["track"]: row for row in rows if row["sent_packets"]}
        expected_out = set(track_names) if direction in ("both", role) else set()
        expected_in = set(track_names) if direction in ("both", other) else set()
        require(set(outgoing) == expected_out, f"{role} published incorrect tracks")
        require(set(incoming) == expected_in, f"{role} received incorrect tracks")
        if not incoming:
            continue
        sent = {
            row["track"]: row["sent_packets"]
            for row in read_result(output, other)["tracks"]
            if row["sent_packets"]
        }
        for name, observed in incoming.items():
            require(observed["received_packets"] == sent[name], f"{role} lost {name} packets")
            require(observed["decoded_frames"] > 0, f"{role} decoded no {name} frames")
        frequency = 440 if other == "listener" else 660
        microphone = incoming["microphone"]
        require(abs(microphone["tone_hz"] - frequency) < 10, f"{role} decoded the wrong tone")
        if "screen" in incoming:
            screen, camera = incoming["screen"], incoming["camera"]
            require(screen["fingerprint"] != camera["fingerprint"], "video tracks decoded alike")
            if stop_screen:
                for continuing in (camera, microphone):
                    require(
                        continuing["last_decoded_us"] - screen["last_decoded_us"] >= 500_000,
                        f"{role} stopped another track with screen share",
                    )
        received.extend(incoming.values())
    if direction == "both" and lan:
        for role in ROLES:
            rows = [row for row in read_result(output, role)["tracks"] if row["received_packets"]]
            overlap = min(row["last_decoded_us"] for row in rows) - max(
                row["first_decoded_us"] for row in rows
            )
            require(overlap >= 5_000_000, f"{role} decoded less than five seconds of overlap")
    if direction == "both" and not lan:
        began = max(row["first_decoded_us"] for row in received)
        ended = min(row["last_decoded_us"] for row in received)
        require(ended - began >= 5_000_000, "less than five seconds of overlapping decoded output")
        print(f"{output.name} decoded overlap {(ended - began) / 1_000_000:.3f}s", flush=True)


def verify_live_media(output: Path, *, stop_screen: bool) -> None:
    published = read_result(output, "listener")["tracks"]
    received = read_result(output, "initiator")["tracks"]
    sent = {row["track"]: row["sent_packets"] for row in published}
    incoming = {row["track"]: row for row in received}
    expected = {"microphone", "camera", "screen"} if stop_screen else {"microphone", "camera"}
    require(set(sent) == set(incoming) == expected, "unexpected live tracks")
    for track, row in incoming.items():
        require(row["received_packets"] == sent[track] and row["decoded_frames"] > 0,
                f"live {track} failed to decode or lost packets")
    require(incoming["microphone"]["samples"] > 0, "microphone decoded no samples")
    if stop_screen:
        screen = incoming["screen"]
        require(screen["fingerprint"] != incoming["camera"]["fingerprint"],
                "screen and camera decoded alike")
        overlap = min(row["last_decoded_us"] for row in incoming.values()) - max(
            row["first_decoded_us"] for row in incoming.values()
        )
        require(overlap >= 2_000_000, "less than two seconds of concurrent live media")
        for track in ("microphone", "camera"):
            require(incoming[track]["last_decoded_us"] - screen["last_decoded_us"] >= 500_000,
                    f"{track} did not continue after screen sharing stopped")
    print("Live tracks and packet counts verified", flush=True)


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    if not ordered:
        return {"count": 0}
    return {
        "count": len(ordered),
        "p50": ordered[math.ceil(len(ordered) * 0.50) - 1],
        "p95": ordered[math.ceil(len(ordered) * 0.95) - 1],
        "max": ordered[-1],
    }


def summarize_hd_camera(output: Path) -> None:
    source = "\n".join((output / name).read_text(encoding="utf-8", errors="replace")
                       for name in ("listener.stderr", "avconv.stderr"))
    frequency = ctypes.c_int64()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    require(bool(kernel.QueryPerformanceFrequency(ctypes.byref(frequency))) and frequency.value > 0,
            "Windows performance clock frequency is unavailable")
    stages: dict[str, dict[int, int]] = {
        name: {} for name in ("ingress", "encoded", "send", "received", "decoded", "displayed")
    }

    def add(stage: str, pts: int, tick: int) -> None:
        require(pts > 0 and tick > 0 and pts not in stages[stage],
                f"invalid or duplicate {stage} timing for PTS {pts}")
        stages[stage][pts] = tick

    for stage, pts, tick in re.findall(
        r"^SKYBER_HD (ingress|encoded|send) (\d+) (\d+)$", source, re.MULTILINE
    ):
        add(stage, int(pts), int(tick))
    raw_counts = re.findall(r"^SKYBER_HD counts (\d+) (\d+) (\d+) (\d+)$",
                            source, re.MULTILINE)
    require(len(raw_counts) == 1, "missing avconv input counters")
    input_frames, replaced, submitted, encoded = map(int, raw_counts[0])
    sender = next(row for row in read_result(output, "listener")["tracks"]
                  if row["track"] == "camera")
    receiver = next(row for row in read_result(output, "initiator")["tracks"]
                    if row["track"] == "camera")
    metrics = receiver["upstream_vlc_metrics"]
    require(metrics["stop_completed"], "VLC did not stop")
    zero_pts_events = {stage: 0 for stage in ("received", "decoded", "displayed")}
    for event in metrics["events"]:
        if event["pts_us"] == 0:
            zero_pts_events[event["stage"]] += 1
        else:
            add(event["stage"], event["pts_us"], event["callback_qpc"])
    require(input_frames == len(stages["ingress"]) == submitted + replaced
            and submitted == encoded == len(stages["encoded"]) == sender["sent_packets"]
            and encoded == len(stages["send"]), "HD encoder frame counts do not reconcile")
    require(stages["send"].keys() == stages["encoded"].keys()
            and stages["encoded"].keys() <= stages["ingress"].keys(),
            "avconv or Kymux changed an encoded capture PTS")
    require(bool(stages["displayed"]), "VLC did not display video frames with a media PTS")
    raw_resources = json.loads((output / "resource-samples.json").read_text(encoding="utf-8"))
    process_summary = {
        name: {"samples": len(rows), "last_sampled_cpu_ms": rows[-1]["process_cpu_us"] / 1000,
               "peak_working_set_bytes": max(row["peak_resident_bytes"] for row in rows)}
        for name, rows in raw_resources["processes"].items() if rows
    }
    require({"ffmpeg", "avconv"} <= process_summary.keys(), "missing capture child resource samples")

    def milliseconds(delta: int) -> float:
        return delta * 1000 / frequency.value

    def cadence(events: dict[int, int], after: int | None = None) -> dict:
        ticks = sorted(tick for tick in events.values() if after is None or tick >= after)
        gaps = [milliseconds(right - left) for left, right in zip(ticks, ticks[1:])]
        return {
            "count": len(ticks),
            "fps": 1000 * len(gaps) / sum(gaps) if sum(gaps) > 0 else None,
            "frame_gap_ms": distribution(gaps),
        }

    latency = {}
    for start, end in (("ingress", "encoded"), ("encoded", "send"),
                       ("send", "received"), ("received", "decoded"),
                       ("decoded", "displayed"), ("ingress", "displayed")):
        matched = stages[start].keys() & stages[end].keys()
        deltas = [stages[end][pts] - stages[start][pts] for pts in matched]
        latency[f"{start}_to_{end}_callback_ms"] = {
            **distribution([milliseconds(ticks) for ticks in deltas if ticks >= 0]),
            "negative_samples": sum(ticks < 0 for ticks in deltas),
            "start_without_end": len(stages[start]) - len(matched),
            "end_without_start": len(stages[end]) - len(matched),
        }
    stable_display = cadence(stages["displayed"],
                             min(stages["displayed"].values()) + frequency.value * 2)
    gap = stable_display["frame_gap_ms"]
    display_matches = stages["displayed"].keys() & stages["ingress"].keys()
    first_display = min(display_matches, key=stages["displayed"].__getitem__) if display_matches else None
    sealed = {
        "clock_domain": "windows_query_performance_counter",
        "clock_frequency_hz": frequency.value,
        "format": "1920x1080 yuv420p; DirectShow MJPEG requested at 30 fps",
        "counts": {"avconv_ingress": input_frames, "raw_replacements": replaced,
                   "submitted": submitted, "encoded": encoded, "sent": sender["sent_packets"],
                   **{stage: metrics[stage] for stage in ("received", "decoded", "displayed")}},
        "configuration_pts_events": zero_pts_events,
        "wall_clock_cadence": {stage: cadence(events) for stage, events in stages.items()},
        "first_display_ingress_to_callback_ms": (
            milliseconds(stages["displayed"][first_display] - stages["ingress"][first_display])
            if first_display is not None else None
        ),
        "display_callback_cadence_after_two_seconds": stable_display,
        "display_callback_cadence_target_met": (
            stable_display["fps"] is not None and stable_display["fps"] >= 29.5
            and gap["p95"] <= 50 and gap["max"] <= 100
        ),
        "latency": latency,
        "resources": process_summary,
        "gpu_engine_utilization": raw_resources["gpu_engine_utilization"],
    }
    (output / "camera-summary.json").write_text(json.dumps(sealed, indent=2) + "\n",
                                                encoding="utf-8")
    print(f"Kyber VLC displayed {metrics['displayed']} of {encoded} encoded frames. "
          f"Camera metrics: {output / 'camera-summary.json'}", flush=True)


def vlc_environment(prefix: Path) -> dict[str, str]:
    rootfs = prefix.resolve(strict=True)
    libraries = [rootfs / "lib", rootfs / "lib/x86_64-linux-gnu", rootfs / "lib64"]
    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join(
        [str(rootfs / "bin"), str(libraries[0]), environment["PATH"]]
    )
    plugin_paths = [path / "vlc/plugins" for path in libraries]
    plugins = next((path for path in plugin_paths if path.is_dir()), None)
    require(plugins is not None, "pinned VLC plugin directory is missing")
    environment["VLC_PLUGIN_PATH"] = str(plugins)
    if sys.platform == "linux":
        environment["LD_LIBRARY_PATH"] = os.pathsep.join(
            [*(str(path) for path in libraries), environment.get("LD_LIBRARY_PATH", "")]
        ).rstrip(os.pathsep)
    return environment


def run_case(
    peer_exe: Path,
    output: Path,
    port: int,
    profile: str = "audio",
    direction: str = "both",
    duration: int = 5800,
    screen_stop: int | None = None,
    failure: str | None = None,
    capture: dict | None = None,
    playback: bool = False,
    audio_output: int | str | None = None,
    sustained: bool = False,
    upstream_avconv_frames: int | None = None,
    upstream_vlc_video: bool = False,
    upstream_ffmpeg: dict[str, str] | None = None,
    upstream_audio: dict[str, dict] | None = None,
    kyber_rootfs: Path | None = None,
) -> None:
    output.mkdir()
    with tempfile.TemporaryDirectory(prefix="skyber-a1-") as tmp, ExitStack() as cleanup:
        directory = Path(tmp)
        token = secrets.token_hex(24)
        for role in ROLES:
            (directory / role).mkdir()
        listener = directory / "listener"
        cert = listener / "cert.pem"
        key = listener / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                "ec_paramgen_curve:prime256v1", "-nodes", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost", "-days", "1",
                "-out", str(cert), "-keyout", str(key),
            ],
            check=True,
            capture_output=True,
        )
        fingerprint_line = subprocess.check_output(
            ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
            text=True,
        )
        fingerprint = fingerprint_line.split("=", maxsplit=1)[1].replace(":", "").strip()
        peers: dict[str, subprocess.Popen[bytes]] = {}
        job = None
        gpu_counter = None
        gpu_samples: dict[str, list[float]] = {}
        if sys.platform == "win32" and (upstream_ffmpeg is not None or upstream_audio is not None):
            job = WindowsPeerJob()
            cleanup.callback(job.close)
        if upstream_ffmpeg is not None:
            try:
                gpu_counter = GpuEngineCounter()
            except OSError:
                pass
            else:
                cleanup.callback(gpu_counter.close)
        for role in ROLES:
            if role == "initiator" and failure == "timeout":
                break
            work = directory / role
            config = {
                "role": role,
                "port": port,
                "fingerprint": fingerprint,
                "secret": token,
                "profile": profile,
                "direction": direction,
                "duration_ms": duration,
                "sustained": sustained,
                "screen_stop_ms": screen_stop,
                "playback_drain_timeout_ms": 12000 if playback else 0,
            }
            if upstream_ffmpeg is not None:
                config["upstream_hd_trial"] = True
                config["playback_drain_timeout_ms"] = 18_000
                if role == "listener":
                    config["upstream_ffmpeg"] = upstream_ffmpeg
            play = playback and role == "initiator"
            if play and audio_output is not None:
                config["audio_output"] = audio_output
            live = capture is not None and role == "listener"
            if capture is not None:
                config["capture_wait_ms"] = 63000
            if live:
                config["capture"] = capture
            if upstream_avconv_frames is not None and role == "listener":
                config["upstream_avconv_frames"] = upstream_avconv_frames
            if upstream_audio is not None:
                config["upstream_audio"] = upstream_audio[role]
            if upstream_avconv_frames is not None and role == "initiator" and not playback:
                config["upstream_avconv_decode"] = True
            if upstream_vlc_video and role == "initiator":
                config["upstream_vlc_video"] = True
                config["playback_drain_timeout_ms"] = 18_000 if upstream_ffmpeg else 12_000
            if role == "initiator" and failure == "auth":
                config["secret"] = secrets.token_hex(24)
            if role == "initiator" and failure == "certificate":
                config["fingerprint"] = "00" * 32
            if role == "initiator" and failure == "track_map":
                config["profile"] = "av"
            (work / "peer.json").write_text(json.dumps(config), encoding="utf-8")
            stdout = cleanup.enter_context((output / f"{role}.stdout").open("wb"))
            stderr = cleanup.enter_context((output / f"{role}.stderr").open("wb"))
            environment = None
            if upstream_vlc_video or upstream_audio is not None:
                environment = vlc_environment(kyber_rootfs or Path("build/kyber-rootfs"))
                if upstream_vlc_video:
                    environment["KYBER_VLC_VERBOSE"] = "1"
            process_group = sys.platform == "linux" and upstream_audio is not None
            peer = subprocess.Popen(
                [str(peer_exe), *(["--capture"] if live else []),
                 *(["--playback"] if play else []), str(work)],
                stdout=stdout,
                stderr=stderr,
                env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=process_group,
            )
            peers[role] = peer
            cleanup.callback(stop_process, peer)
            if process_group:
                cleanup.callback(stop_media_process_group, peer.pid)
            if job is not None:
                job.assign(peer.pid)
            if role == "listener":
                await_marker(work / "ready", peer, time.monotonic() + 5)

        if failure == "hangup":
            await_marker(listener / "microphone.receiving", peers["listener"], time.monotonic() + 6)
            stop_process(peers["initiator"])
        timeout_seconds = (
            duration / 1000 + 85
            if capture is not None
            else duration / 1000 + 35
            if upstream_ffmpeg is not None or upstream_audio is not None
            else 35
            if playback or upstream_vlc_video
            else 20
        )
        try:
            capture_logs = None
            if upstream_ffmpeg is not None:
                capture_logs = {"": output / "listener.stderr"}
            elif upstream_audio is not None:
                capture_logs = {role: output / f"{role}.stderr" for role in ROLES
                                if upstream_audio[role]["capture"] is not None}
            resources = monitor_processes(
                peers, timeout_seconds,
                capture_logs=capture_logs,
                gpu_counter=gpu_counter,
                gpu_samples=gpu_samples,
            )
        finally:
            if upstream_ffmpeg is not None:
                for name in ("ffmpeg.stderr", "avconv.stderr"):
                    source_log = listener / name
                    if source_log.is_file():
                        shutil.copyfile(source_log, output / name)
            if upstream_audio is not None:
                for role in ROLES:
                    for name in ("ffmpeg-audio.stderr", "avconv-audio.stderr"):
                        source_log = directory / role / name
                        if source_log.is_file():
                            shutil.copyfile(source_log, output / f"{role}.{name}")
        (output / "resource-samples.json").write_text(json.dumps({
            "clock_domain": "test_runner_monotonic_us_since_launch",
            "processes": resources,
            "gpu_engine_utilization": {
                "method": "busiest reported GPU engine per process per sample",
                "processes": {
                    name: ({"samples": len(rows), "peak_percent": max(rows)}
                           if (rows := gpu_samples.get(name)) else {"samples": 0})
                    for name in resources
                },
            } if upstream_ffmpeg is not None else None,
        }, indent=2) + "\n", encoding="utf-8")
        if failure is None:
            verify_resource_samples(resources)
        for role, peer in peers.items():
            require((peer.returncode == 0) == (failure is None),
                    f"{role} unexpected exit {peer.returncode}")
        if failure == "auth":
            require("authentication rejected" in read_stderr(output, "listener"), "wrong auth error")
        if failure == "timeout":
            require("connection timed out" in read_stderr(output, "listener"), "wrong timeout error")
        if failure == "certificate":
            require("Certificate hash mismatch" in read_stderr(output, "initiator"), "wrong TLS error")
        if failure == "track_map":
            require(
                any(
                    any(message in read_stderr(output, role) for message in (
                        "unexpected remote",
                        "peer did not configure",
                    ))
                    for role in ROLES
                ),
                "neither peer rejected the mismatched track map",
            )
        if failure == "capture_cancelled":
            require("Screen selection cancelled" in read_stderr(output, "listener"),
                    "screen picker did not report cancellation")
            require(not any((directory / "initiator").glob("*.receiving")),
                    "media was received after cancelling consent")
        if failure is None and capture is not None:
            for role in ROLES:
                verify_transport(read_result(output, role))
            verify_live_media(output, stop_screen=screen_stop is not None)
        if failure is None and capture is None:
            for role in ROLES:
                verify_transport(read_result(output, role))
        if failure is None and not upstream_vlc_video and upstream_audio is None:
            verify_media(output, profile, direction, screen_stop is not None,
                         lan=sys.platform != "win32")
        if failure is None and playback:
            for row in read_result(output, "initiator")["tracks"]:
                if not row["received_packets"]:
                    continue
                track = row["track"]
                expected = row["samples"] * 4 if track == "microphone" else row["decoded_frames"] * 86400
                require(row.get("playback_bytes") == expected and expected > 0,
                        f"{track} playback did not receive every decoded frame")
                if track in ("camera", "screen"):
                    events = row.get("presentation_events", [])
                    require(bool(events), f"{track} has no native presentation events")
                    packet_ids = {sample["packet_id_us"] for sample in row["timings"]}
                    require(all(event["packet_id_us"] in packet_ids
                                and event["helper_clock_domain"] == "playback_helper_monotonic_us_since_start"
                                for event in events),
                            f"{track} presentation event does not match a decoded packet")
                    require(all(left["helper_timestamp_us"] < right["helper_timestamp_us"]
                                for left, right in zip(events, events[1:])),
                            f"{track} presentation clock is not increasing")
                    summary = row.get("presentation_summary", {})
                    superseded = row.get("presentation_superseded_frames")
                    require(summary.get("presented_frames") == len(events)
                            and summary.get("decoded_frames_without_paint_event")
                                == max(0, row["decoded_frames"] - len(events))
                            and isinstance(superseded, int)
                            and 0 <= superseded
                                <= summary["decoded_frames_without_paint_event"]
                            and summary.get("clock_domain") == "playback_helper_monotonic_us_since_start"
                            and summary.get("inter_event_interval_us", {}).get("samples")
                                == max(0, len(events) - 1),
                            f"{track} presentation summary is incomplete")
            for track in ("camera", "screen"):
                if profile == "av_with_screen" or (profile == "av" and track == "camera"):
                    require(f"{track} frames" in read_stderr(output, "initiator"),
                            f"{track} viewer did not report presentation")
            require("stereo sample frames" in read_stderr(output, "initiator"),
                    "audio helper did not report completed playback")
            audio = read_result(output, "initiator")["tracks"]
            audio = next(row for row in audio if row["track"] == "microphone")
            drain_events = audio.get("audio_drain_events", [])
            require(len(drain_events) == 1
                    and drain_events[0].get("sample_frames") == audio["samples"]
                    and drain_events[0].get("helper_timestamp_us", 0) > 0
                    and drain_events[0].get("helper_clock_domain")
                        == "playback_helper_monotonic_us_since_start",
                    "audio helper drain event does not match decoded sample frames")
        if failure is None and sys.platform == "win32":
            usage = {role: process_cpu_ms(peer.pid) for role, peer in peers.items()}
            (output / "cpu-ms.json").write_text(json.dumps(usage), encoding="utf-8")
    print(f"{output.name} passed", flush=True)


def read_stderr(output: Path, role: str) -> str:
    return (output / f"{role}.stderr").read_text(encoding="utf-8", errors="replace")


def stop_process(peer: subprocess.Popen[bytes]) -> None:
    if peer.poll() is None:
        peer.kill()
        peer.wait(timeout=5)


def stop_media_process_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass


def summarize_audio(output: Path, captures: dict[str, dict], duration: int,
                    source: str) -> None:
    results = {role: read_result(output, role)["tracks"] for role in ROLES}
    resources = json.loads((output / "resource-samples.json").read_text(encoding="utf-8"))
    summaries = {}
    for role, config in captures.items():
        if config["capture"] is None:
            continue
        remote = next(peer for peer in ROLES if peer != role)
        sent = next(row for row in results[role] if row["sent_packets"])
        received = next(row for row in results[remote] if row.get("upstream_audio_metrics"))
        log = (output / f"{role}.avconv-audio.stderr").read_text(encoding="utf-8")
        counters = re.findall(r"^SKYBER_AUDIO counts (.+)$", log, re.MULTILINE)
        require(len(counters) == 1, "missing audio capture counters")
        samples, near_silent, gaps, encoded, queue_peak, max_gap = map(int, counters[0].split()[:6])
        rms, peak = map(float, counters[0].split()[6:])
        ingress = [(int(pts), int(tick), int(count)) for pts, tick, count in
                   re.findall(r"^SKYBER_AUDIO ingress (\d+) (\d+) (\d+)$", log, re.MULTILINE)]
        coded = [(int(pts), int(tick), int(count)) for pts, tick, count in
                 re.findall(r"^SKYBER_AUDIO encoded (\d+) (\d+) (\d+)$", log, re.MULTILINE)]
        require(samples == sum(row[2] for row in ingress) and 0 < queue_peak <= 4800,
                "capture sample count or PCM queue limit mismatch")
        require(encoded == sent["sent_packets"] == received["received_packets"] == len(coded),
                "reliable Opus packet counts do not reconcile")
        require([x[0] for x in coded] == [row["packet_id_us"] for row in received["timings"]],
                "received Opus timestamps differ from the encoder timeline")
        metrics = received["upstream_audio_metrics"]
        require(metrics["playback_started"] and metrics["stopped"] and not metrics["missing_samples"],
                "VLC playback lifecycle or audio transport check failed")
        frequency = ctypes.c_int64(1_000_000)
        if sys.platform == "win32":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            require(bool(kernel.QueryPerformanceFrequency(ctypes.byref(frequency))),
                    "Windows performance clock frequency is unavailable")
        elapsed_ms = lambda ticks: ticks * 1000 / frequency.value
        kycom_by_pts = {int(pts): int(tick) for pts, tick in re.findall(
            r"^SKYBER_AUDIO kycom (\d+) (\d+)$", read_stderr(output, remote), re.MULTILINE)}
        # Source packet boundaries can differ from the Opus block boundaries.
        # Count samples in the FIFO to find the chunk that completed each block.
        sample_ends = list(accumulate(count for _, _, count in ingress))
        frame_samples = config.get("profile", {}).get("frame_ms", 20) * 48
        expected_blocks = (samples + frame_samples - 1) // frame_samples
        require(expected_blocks <= len(coded) <= expected_blocks + 1,
                "unexpected number of Opus codec or flush packets")
        block_ready = {
            pts: ingress[bisect_left(sample_ends, min(samples, (index + 1) * frame_samples))][1]
            for index, (pts, _, _) in enumerate(coded[:expected_blocks])
        }
        silent = peak <= 0.001
        coverage = samples / (duration * 48_000)
        summaries[role] = {
            "pcm_samples": samples,
            "coverage": coverage,
            "near_silent_samples": near_silent,
            "silent": silent,
            "signal_rms": rms,
            "signal_peak": peak,
            "source_pts_discontinuities": gaps,
            "max_source_pts_gap_samples": max_gap,
            "source_arrival_gap_ms": distribution([
                elapsed_ms(right[1] - left[1]) for left, right in zip(ingress, ingress[1:])
            ]),
            "peak_queue_samples": queue_peak,
            "encoded_packets": encoded,
            "encoded_packet_duration_samples_including_encoder_delay": sum(row[2] for row in coded),
            "received_packets": received["received_packets"],
            "pcm_block_ready_to_encoder_ms": distribution([
                elapsed_ms(tick - block_ready[pts]) for pts, tick, _ in coded
                if pts in block_ready and tick >= block_ready[pts]
            ]),
            "pcm_block_ready_to_kycom_ms": distribution([
                elapsed_ms(tick - block_ready[pts]) for pts, tick in kycom_by_pts.items()
                if pts in block_ready and tick >= block_ready[pts]
            ]),
            "vlc_audio": metrics,
            "vlc_decoded_samples": None,
            "output_underruns": None,
        }
    (output / "audio-summary.json").write_text(json.dumps({
        "senders": summaries,
        "resources": {name: {"sampled_cpu_ms": rows[-1]["process_cpu_us"] / 1000,
                             "peak_working_set_bytes": max(row["peak_resident_bytes"] for row in rows)}
                      for name, rows in resources["processes"].items() if rows},
    }, indent=2) + "\n", encoding="utf-8")
    for role, summary in summaries.items():
        require(summary["silent"] == (source == "silence"),
                f"{role} source samples were unexpectedly {'silent' if summary['silent'] else 'audible'}")
        require(summary["coverage"] >= 0.995, f"{role} capture coverage fell below 99.5%")
        require(summary["max_source_pts_gap_samples"] <= 9600
                and summary["source_arrival_gap_ms"].get("max", 0) <= 200,
                f"{role} source discontinuity exceeded 200 ms")
        if source != "microphone":
            require(summary["pcm_samples"] == duration * 48_000
                    and summary["source_pts_discontinuities"] == 0,
                    f"{role} synthetic PCM continuity mismatch")
    print(f"Audio metrics: {output / 'audio-summary.json'}", flush=True)


def ffmpeg_executable(path: Path | None) -> Path:
    executable = path or shutil.which("ffmpeg")
    require(executable is not None, "FFmpeg is missing from PATH and --ffmpeg was omitted")
    executable = Path(executable).resolve(strict=True)
    require(executable.is_file(), "FFmpeg path is not an executable file")
    return executable


def verify_microphone_name(executable: Path, name: str) -> None:
    if sys.platform == "win32":
        devices = subprocess.run([
            str(executable), "-hide_banner", "-f", "dshow", "-list_devices", "true",
            "-i", "dummy",
        ], capture_output=True, timeout=5)
        listing = devices.stderr.decode("utf-8", errors="replace")
        identities = []
        current_audio = False
        for line in listing.splitlines():
            match = re.search(r'\]\s+"(.+)" \((audio|video|none)\)$', line)
            if match:
                current_audio = match[2] == "audio"
                if current_audio:
                    identities.append(match[1])
            elif current_audio:
                alternate = re.search(r'Alternative name "(.+)"$', line)
                if alternate:
                    identities.append(alternate[1])
                    current_audio = False
        require(identities.count(name) == 1,
                "select a unique DirectShow audio device name or its alternative identifier")
    else:
        listed = subprocess.check_output(["pactl", "--format=json", "list", "sources"], timeout=5)
        devices = json.loads(listed)
        require(sum(row.get("name") == name and name.startswith("alsa_input.")
                    and not name.endswith(".monitor") for row in devices) == 1,
                "select a named hardware microphone from pactl list sources")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("peer", type=Path)
    parser.add_argument("--output", type=Path, default=Path("target/a1/runs"))
    parser.add_argument("--audio-only", action="store_true")
    parser.add_argument("--upstream-avconv-frames", type=int,
                        help="run the synthetic Kyber avconv video through Kymux instead of the full suite")
    parser.add_argument("--upstream-vlc-presentation", action="store_true",
                        help="present synthetic Kymux video in Kyber's pinned VLC player")
    parser.add_argument("--upstream-avconv-camera", action="store_true",
                        help="capture a Windows webcam through Kyber avconv, Kymux and VLC")
    parser.add_argument("--camera-device", help="DirectShow device name (default: c922 Pro Stream Webcam)")
    parser.add_argument("--ffmpeg", type=Path, help="FFmpeg executable (defaults to the FFmpeg on PATH)")
    parser.add_argument("--camera-duration", type=int, help="capture duration in seconds")
    parser.add_argument("--audio-source", choices=("tone", "silence", "microphone"))
    parser.add_argument("--microphone", help="exact DirectShow or PulseAudio physical microphone name")
    parser.add_argument("--audio-duration", type=int, default=5, help="capture duration in seconds")
    parser.add_argument("--audio-direction", choices=("listener", "initiator", "both"), default="listener")
    parser.add_argument("--opus-channels", type=int, choices=(1, 2), default=1)
    parser.add_argument("--opus-bitrate", type=int, default=64000)
    parser.add_argument("--opus-frame-ms", type=int, choices=(10, 20, 40), default=20)
    parser.add_argument("--kyber-rootfs", type=Path, help="pinned SDK VLC install prefix")
    parser.add_argument("--playback", action="store_true",
                        help="show the received test video using the existing A1 presentation helper")
    args = parser.parse_args()
    peer_exe = args.peer.resolve(strict=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    output = args.output / stamp
    output.mkdir(parents=True)
    print(f"Gate A1 results directory {output}", flush=True)
    require(args.upstream_avconv_camera or (args.camera_device is None and args.camera_duration is None),
            "camera options require --upstream-avconv-camera")
    require(args.microphone is None or args.audio_source == "microphone",
            "--microphone requires --audio-source microphone")
    if args.audio_source:
        require(not (args.upstream_avconv_camera or args.upstream_avconv_frames is not None
                     or args.upstream_vlc_presentation or args.playback or args.audio_only),
                "upstream audio is an audio-only test")
        require(sys.platform in ("win32", "linux"), "upstream audio requires Windows or Linux")
        require(1 <= args.audio_duration <= 300, "invalid audio duration")
        require(16_000 <= args.opus_bitrate <= 128_000, "unsupported Opus bitrate")
        require(args.audio_source != "microphone"
                or (args.microphone and args.audio_direction != "both"),
                "use a named physical microphone with one sending role on localhost")
        capture = {"microphone": args.microphone} if args.microphone else args.audio_source
        executable = ffmpeg_executable(args.ffmpeg)
        if args.microphone:
            verify_microphone_name(executable, args.microphone)
        captures = {
            role: {
                "capture": capture if args.audio_direction in (role, "both") else None,
                "ffmpeg": str(executable),
                "profile": {"channels": args.opus_channels, "bitrate": args.opus_bitrate,
                            "frame_ms": args.opus_frame_ms},
            } for role in ROLES
        }
        case = output / "upstream-audio"
        run_case(peer_exe, case, available_port(), direction=args.audio_direction,
                 duration=args.audio_duration * 1000, upstream_audio=captures,
                 kyber_rootfs=args.kyber_rootfs)
        summarize_audio(case, captures, args.audio_duration, args.audio_source)
        return
    require(sys.platform == "win32", "Gate A1 video peer tests run on the Windows host")
    if args.upstream_avconv_camera:
        require(args.upstream_vlc_presentation and args.upstream_avconv_frames is None
                and not args.playback, "camera proof requires upstream VLC and live camera input")
        require(sys.platform == "win32", "upstream camera proof requires Windows")
        duration = args.camera_duration if args.camera_duration is not None else 15
        require(1 <= duration <= 300, "invalid camera duration")
        case = output / "upstream-avconv-camera"
        run_case(peer_exe, case, available_port(), "av", "listener", duration=duration * 1000,
                 upstream_vlc_video=True, upstream_ffmpeg={
                     "executable": str(ffmpeg_executable(args.ffmpeg)),
                     "device": args.camera_device or "c922 Pro Stream Webcam",
                 }, kyber_rootfs=args.kyber_rootfs)
        summarize_hd_camera(case)
    elif args.upstream_vlc_presentation:
        require(args.upstream_avconv_frames is not None,
                "--upstream-vlc-presentation requires --upstream-avconv-frames")
        frames = args.upstream_avconv_frames
        require(1 <= frames <= 1000, "upstream VLC presentation frame count must be 1..1000")
        case = output / "upstream-vlc-presentation"
        run_case(peer_exe, case, available_port(), "av", "listener", duration=10_000,
                 upstream_avconv_frames=frames, upstream_vlc_video=True)
        sender = read_result(case, "listener")
        receiver = read_result(case, "initiator")
        camera_sent = next(row for row in sender["tracks"] if row["track"] == "camera")
        camera_player = next(row for row in receiver["tracks"] if row["track"] == "camera")
        metrics = camera_player.get("upstream_vlc_metrics", {})
        require(camera_sent["sent_packets"] == frames,
                "synthetic camera source did not send the requested packet count")
        require(metrics.get("decoded", 0) > 0 and metrics.get("displayed", 0) > 0,
                "Kyber VLC did not decode and display synthetic video frames")
        print(f"Kyber VLC presented {metrics['displayed']} of {frames} synthetic frames",
              flush=True)
    elif args.upstream_avconv_frames is not None:
        require(1 <= args.upstream_avconv_frames <= 1000,
                "upstream avconv Kymux test frame count must be 1..1000")
        run_case(peer_exe, output / "upstream-avconv-video", available_port(),
                 "av", "listener", duration=10_000, playback=args.playback,
                 upstream_avconv_frames=args.upstream_avconv_frames)
        verify_media(output / "upstream-avconv-video", "av", "listener", False)
        receiver = read_result(output / "upstream-avconv-video", "initiator")
        camera = next(row for row in receiver["tracks"] if row["track"] == "camera")
        if not args.playback:
            require(camera.get("decoder_backend") == "kyber-avconv-h264"
                    and camera["decoded_frames"] == args.upstream_avconv_frames,
                    "Kymux camera packets were not decoded by the pinned Kyber avconv graph")
    else:
        require(not args.playback, "--playback requires --upstream-avconv-frames")
        require(not args.upstream_vlc_presentation,
                "--upstream-vlc-presentation requires --upstream-avconv-frames")
        run_suite(peer_exe, output, args.audio_only)


def run_suite(peer_exe: Path, output: Path, audio_only: bool = False) -> None:
    port = available_port()
    overlap_margin = 1500 if sys.platform == "linux" else 0
    run_case(peer_exe, output / "audio-both", port, duration=5800 + overlap_margin)
    if audio_only:
        return
    run_case(peer_exe, output / "av-listener", port, "av", "listener", 2000)
    run_case(peer_exe, output / "av-initiator", port, "av", "initiator", 2000)
    run_case(peer_exe, output / "concurrent-screen-stop", port, "av_with_screen", duration=6500 + overlap_margin,
             screen_stop=5400 + overlap_margin)
    for error in ("auth", "certificate", "track_map", "timeout", "hangup"):
        run_case(peer_exe, output / error, port, failure=error)
    run_case(peer_exe, output / "rejoin-same-port", port, "av", "listener", 1000)


if __name__ == "__main__":
    main()
