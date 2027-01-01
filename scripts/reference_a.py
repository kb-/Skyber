"""Run an unmodified Kyber Desktop client. Python 3.11+ standard library."""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from datetime import datetime, timezone

RELEASE = "0.30.0"
ROOT = Path(__file__).resolve().parents[1]
NETWORKS = tuple(ipaddress.IPv4Network(n) for n in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def client_args(host: str, port: int) -> list[str]:
    address = ipaddress.IPv4Address(host)
    local = host == "127.0.0.1"
    if not local and not any(address in net for net in NETWORKS):
        raise ValueError("Use 127.0.0.1 or a trusted RFC1918 IPv4 server")
    if not 1 <= port <= 65535:
        raise ValueError("Invalid port")
    return ["--inputs=false", "--audio=false" if local else "--audio=true",
            "--port", str(port), host]


def inspect_bundle(folder: Path) -> dict[str, object]:
    config = folder / "kyber_config.toml"
    if not config.is_file():
        raise ValueError("Select the extracted desktop bundle containing kyber_config.toml")
    with config.open("rb") as stream:
        settings = tomllib.load(stream)
    hashes: dict[str, str] = {}
    for name in ("client.exe", "controller.exe", "kyavserver.exe"):
        matches = list(folder.rglob(name)) if name == "kyavserver.exe" else [folder / name]
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one {name} in the desktop bundle")
        with matches[0].open("rb") as stream:
            hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    backend = settings.get("kyavserver", {}).get("backend", "unspecified")
    if backend not in ("txproto", "libavconv", "unspecified"):
        raise ValueError("Unrecognized backend. Check the bundle version")
    port = settings.get("kycontroller", {}).get("port", 8080)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid controller port")
    return {"target_release": RELEASE, "local_bundle_sha256": hashes, "local_config_backend": backend,
            "local_config_port": port}


def summarize(path: Path) -> dict[str, object]:
    """One elapsed time in milliseconds per matched event, nearest-rank p95."""
    values = sorted(float(line) for line in path.read_text(encoding="utf-8-sig").splitlines()
                    if line.strip())
    if not values or not all(math.isfinite(x) and x >= 0 for x in values):
        raise ValueError("Expected finite nonnegative milliseconds, one per line")
    n = len(values)
    return {"matched": n, "median_ms": values[n // 2] / 2 + values[(n - 1) // 2] / 2,
            "p95_ms": values[math.ceil(0.95 * n) - 1], "max_ms": values[-1]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check", "video", "av", "summary"])
    parser.add_argument("path", type=Path, help="Desktop bundle folder or timing file for summary")
    parser.add_argument("--server", help="Separate physical LAN server for av")
    parser.add_argument("--port", type=int)
    parser.add_argument("--confirm-release", choices=[RELEASE],
                        help="Operator verified the stock release and isolated setup")
    args = parser.parse_args()
    if args.mode == "summary":
        print(json.dumps(summarize(args.path), indent=2))
        return 0
    folder = args.path.resolve()
    report = inspect_bundle(folder)
    if args.mode == "check":
        print(json.dumps(report, indent=2))
        return 0
    if args.confirm_release != RELEASE:
        parser.error(f"Verify the bundle and isolated setup before --confirm-release {RELEASE}")
    if args.mode == "av":
        if not args.server or args.server == "127.0.0.1":
            parser.error("av requires a separate --server LAN address")
        host = args.server
        port = 8080 if args.port is None else args.port
    else:
        if args.server is not None:
            parser.error("video is localhost only")
        host = "127.0.0.1"
        port = int(str(report["local_config_port"])) if args.port is None else args.port
    command = [str(folder / "client.exe"), *client_args(host, port)]
    if os.name != "nt":
        raise RuntimeError("Run from native Windows in the interactive desktop session")
    if args.mode == "av":
        from socket import getaddrinfo, gethostname, AF_INET
        if host in {item[4][0] for item in getaddrinfo(gethostname(), None, AF_INET)}:
            raise ValueError("Use a separate machine for system audio")
    start = datetime.now(timezone.utc)
    out = ROOT / "target" / "reference-a" / start.strftime("%Y%m%dT%H%M%S%fZ")
    out.mkdir(parents=True)
    result = out / "session.json"
    report.update(mode=args.mode, operator_release=args.confirm_release, started_utc=start.isoformat(),
                  port=port, status="launch requested", media_verified=False)
    result.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Session record: {result}", flush=True)
    code = subprocess.run(command, cwd=folder, check=False).returncode
    report.update(status="client exited", exit_code=code,
                  ended_utc=datetime.now(timezone.utc).isoformat())
    result.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
