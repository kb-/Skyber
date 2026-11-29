#!/usr/bin/env bash
# Build and stage the upstream media trial on x86_64 Linux.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=$(realpath -m "${1:?usage: bash scripts/build-kyber-media-linux.sh BUILD_DIRECTORY [PEER_OUTPUT] [PINNED_SDK_ROOTFS]}")
output=$(realpath -m "${2:-$repo/target/a2/linux}")
prefix=$(realpath -m "${3:-$work/rootfs}")
sdk="$work/kysdk"
revision=ebca32a08f6488ea23750943ded52119efd584d6

[[ $(uname -sm) == 'Linux x86_64' ]]
for tool in cc pkg-config cargo ffmpeg; do
    command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done
[[ -f $output/libskyber_a1_codecs.so ]] || {
    echo "Stage the existing peer's transitional codec library with scripts/build-a2-linux.sh first." >&2
    exit 1
}
# The SDK build installs its native dependencies under the chosen prefix.
# Keep source, package archives and build trees in the same workspace for retries.
system_pc=$(pkg-config --variable pc_path pkg-config)
sdk_pc="$prefix/lib/pkgconfig:$prefix/lib/x86_64-linux-gnu/pkgconfig:$prefix/lib64/pkgconfig"
export PKG_CONFIG_LIBDIR="$sdk_pc:$system_pc"
unset PKG_CONFIG_PATH
if [[ -n ${3:-} ]]; then
    PKG_CONFIG_LIBDIR="$sdk_pc" pkg-config --exists libavconv libavgrab libavformat libvlc || {
        echo "Expected the installed Kyber SDK ($revision) at $prefix." >&2
        exit 1
    }
else
    for tool in git meson ninja; do
        command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
    done
    mkdir -p "$work" "$prefix"
    export MESON_PACKAGE_CACHE_DIR="$work/meson-packages"
    mkdir -p "$MESON_PACKAGE_CACHE_DIR"
    if [[ ! -d $sdk/.git ]]; then
        git clone --no-checkout https://gitlab.com/kyber/core/kysdk.git "$sdk"
    fi
    git -C "$sdk" checkout --detach "$revision"
    git -C "$sdk" submodule update --init --recursive
    [[ $(git -C "$sdk" rev-parse HEAD) == "$revision" ]]
    if ! PKG_CONFIG_LIBDIR="$sdk_pc" pkg-config --exists libavconv libavgrab libavformat libvlc; then
        (cd "$sdk/kymedia" && bash ./build-linux.sh -d -o "$prefix")
    fi
fi

cd "$repo"
read -r -a source_flags <<< "$(pkg-config --cflags --libs libavconv libavgrab libavformat)"
read -r -a decoder_flags <<< "$(pkg-config --cflags --libs libavconv)"
cc -std=c11 -O2 -Wall -Wextra -Werror -pthread native/kyber/avconv_frame_source_probe.c \
    -o "$output/skyber-avconv-frame-probe" "${source_flags[@]}" -lm
cc -std=c11 -O2 -Wall -Wextra -Werror native/kyber/avconv_packet_decode_probe.c \
    -o "$output/skyber-avconv-packet-decode-probe" "${decoder_flags[@]}"
export CARGO_TARGET_DIR="$work/cargo-target"
export SKYBER_A1_NATIVE_DIR="$output"
cargo build --locked --release --target x86_64-unknown-linux-gnu -p skyber-media-kyber \
    --features a1-native,upstream-vlc-player --bin skyber-a1-peer
install -m 755 "$CARGO_TARGET_DIR/x86_64-unknown-linux-gnu/release/skyber-a1-peer" \
    "$output/skyber-a1-vlc-peer"
printf 'Peer: %s\nKyber rootfs: %s\n' "$output/skyber-a1-vlc-peer" "$prefix"
