# Reference A — stock Kyber Desktop on Windows 11

Status: prepared, hardware measurements pending. This is a one-way desktop and
system-audio reference. It excludes Skyber peers, capture adapters, codecs,
relays and KyberNow patches. Keep webcam, microphone and duplex results separate.

## Prepare

1. Obtain the official [Windows desktop client/server ZIP](https://gitlab.com/kyber/apps/kyber-desktop/-/releases)
   for 0.30.0. Verify the release, provenance and any published checksums.
   Record the archive SHA-256 with Get-FileHash. See the
   [0.30.0 release notes](https://docs.kyber.tech/blog/kyber-0-30-0/).
   Use the same release on both machines. Skyber's separate SDK build remains
   pinned to 0.29.0. Never copy those DLLs into this bundle or claim SDK parity.
   Stop if the version is unavailable. The existing build-kyber-windows.ps1
   builds dependencies and a client library only. Do not start kyavserver.exe directly.
2. Extract into a dedicated local folder. From the repository root with Python 3.11+:

~~~powershell
$bundle = 'C:\Kyber\0.30.0'
py -3.13 scripts/reference_a.py check $bundle
~~~

Check reads the local TOML and hashes the executables. It cannot certify
their version, effective service configuration or the remote server.
Use the release README and bundled config as authority if names or options
differ from [current Windows instructions](https://docs.kyber.tech/docs/GettingStarted/Kyber-installation-notes-windows/).
Resolve discrepancies before launching. Never mix binaries from different builds.

3. Use a disposable desktop with no private content. Disconnect external networks
   for localhost. For LAN use an isolated link with only the trusted client.
   Before starting the server replace sample credentials, disable unused auth
   methods including development JWT keys, and restrict inbound TCP and UDP
   (default 8080) to the test client only. Verify server identity out of band.
   Client input flags do not restrict other clients. Do not publish this service.
4. Check for an existing Kyber service first. Avoid replacing or uninstalling it.
   On a clean host, review the release scripts and run install_service.bat then
   start_service.bat from the bundle in an elevated console. This installs a
   persistent auto-start service. Keep the launcher unelevated. Confirm the
   running service uses this bundle and record the actual backend from server logs.
   The launcher never installs services, changes firewall rules or saves credentials.

## First run on one PC

~~~powershell
Start-Process .\scripts\reference_a_clock.html
py -3.13 scripts/reference_a.py video $bundle --confirm-release 0.30.0
~~~

Authenticate interactively. This follows the [pinned localhost guidance](https://gitlab.com/kyber/core/kyctl/-/blob/92c632f9e889917a34aaa7697fb88b4991054b1c/README.md#L199)
with audio and remote inputs disabled. Keep the source clock visible and the
windowed client on a second display if possible. Avoid covering the clock or
measuring nested copies. Confirm moving video, close the client, then reconnect.
Record stalls, recursion and any failed launch. A clean client exit alone proves
nothing about rendering. Local sessions write a minimal record under target/reference-a/.

## Physical LAN audio and video

On the separate Windows client use the same verified desktop bundle. Open the
clock on the server only. Replace the example address with the server LAN IP.
Never connect back to the same PC via its LAN address or an alias.

~~~powershell
py -3.13 scripts/reference_a.py av $bundle --server 192.168.1.20 --confirm-release 0.30.0
~~~

Use --port for a nonstandard port. Play a local synchronized flash/click test
clip on the server at comfortable volume. Confirm system sound and moving
video at the receiver. No microphone or remote controls are required.
Close the client after each run. After testing, stop the test service using
stop_service.bat and remove the temporary installation with uninstall_service.bat
from its folder as administrator. Confirm it is gone before restoring networking.

## Measurements

Run shipped media defaults first. If supported by the 0.30.0 bundle, compare
txproto and libavconv via the bundled [kyavserver] backend setting, restarting
the service between runs. Check logs for the effective backend and hardware
codec. Keep resolution, refresh rate, encoder, bitrate and network fixed where
possible. Label any other differences. Use three 60 s runs after 10 s warm-up
then a 5 min stability check. Record startup separately.

Film both displays together at high frame rate, preferably 240 fps or higher.
Subtract the received clock reading from the simultaneous original reading.
This estimates the visible desktop delay, with display refresh, scanout and
browser sampling uncertainty. Clock digits do not imply millisecond accuracy.
Sample at least 100 events distributed through each run. Record freezes and
unmatched events separately. Save one nonnegative delay in ms per line.

~~~powershell
py -3.13 scripts/reference_a.py summary target/reference-a/video-ms.txt
~~~

For LAN audio use a common two-channel recorder to compare source and remote
sound onsets. Measure remote click minus remote flash and subtract the source
click minus source flash, correcting recorder offsets and sound propagation.
Positive means added audio lag. Keep signed offsets separate from the delay
summary. Compare early and late windows for drift. Mark unavailable values
unknown. Do not infer physical latency from throughput or configured buffers.

Record per run: release/hash, host and client builds, backend, encoder/decoder,
resolution, refresh and displayed fps, path, CPU/GPU, startup, matched/missing
counts, median/p95/max delays, signed A/V offset, drift, glitches, reconnect and
cleanup. Retain only sanitized observations. No private media or credentials in Git.

Fast checks: py -3.13 scripts/test_reference_a.py -v
