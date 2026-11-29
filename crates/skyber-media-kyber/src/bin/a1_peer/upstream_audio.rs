use std::{
    path::{Path, PathBuf},
    process::Stdio,
    time::{Duration, Instant},
};

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use kymux::types;
use serde::Deserialize;
use skyber_core::Track;
#[cfg(feature = "upstream-vlc-player")]
use skyber_media_kyber::transport::Inbound;
use skyber_media_kyber::transport::Outbound;
use tokio::{io::AsyncReadExt, process::Command, time::timeout};

use crate::{
    HD_STALL_TIMEOUT, Observed, TimingSample, codec, elapsed_micros, media, read_avconv_record,
    timing_summary,
};

const SEND_BUDGET: Duration = Duration::from_millis(100);
const STARTUP_TIMEOUT: Duration = Duration::from_secs(8);
const MAX_PACKETS: usize = 30_002;

#[derive(Clone, Copy, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct OpusProfile {
    channels: Option<u8>,
    bitrate: Option<u32>,
    frame_ms: Option<u8>,
}

impl OpusProfile {
    fn channels(self) -> u8 {
        self.channels.unwrap_or(1)
    }

    fn bitrate(self) -> u32 {
        self.bitrate.unwrap_or(64_000)
    }

    fn frame_ms(self) -> u8 {
        self.frame_ms.unwrap_or(20)
    }

    fn samples(self) -> u16 {
        48 * u16::from(self.frame_ms())
    }

    fn validate(self) -> Result<()> {
        ensure!(
            matches!(self.channels(), 1 | 2)
                && (16_000..=128_000).contains(&self.bitrate())
                && matches!(self.frame_ms(), 10 | 20 | 40),
            "unsupported 48 kHz Opus profile"
        );
        Ok(())
    }
}

#[derive(Clone, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Source {
    Tone,
    Silence,
    Microphone(String),
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct AudioRun {
    pub(super) capture: Option<Source>,
    ffmpeg: Option<PathBuf>,
    #[serde(default)]
    profile: OpusProfile,
    #[serde(skip)]
    logs: PathBuf,
}

impl AudioRun {
    pub(super) fn configure(&mut self, directory: &Path, sending: bool) -> Result<()> {
        self.profile.validate()?;
        ensure!(
            sending == self.capture.is_some(),
            "audio source must match the sending role"
        );
        if sending && !matches!(self.capture.as_ref(), Some(Source::Microphone(_))) {
            ensure!(
                self.ffmpeg.as_ref().is_some_and(|path| path.is_absolute()),
                "synthetic audio requires an absolute FFmpeg path"
            );
        }
        if let Some(Source::Microphone(device)) = &self.capture {
            let name = device.trim();
            let lowered = name.to_ascii_lowercase();
            ensure!(
                !name.is_empty()
                    && name == device
                    && name.len() <= 256
                    && !name.chars().any(char::is_control)
                    && !matches!(lowered.as_str(), "default" | "dummy")
                    && !lowered.starts_with("device:")
                    && !lowered.contains("stereo mix")
                    && !lowered.contains("what u hear")
                    && !lowered.contains("loopback")
                    && !lowered.ends_with(".monitor")
                    && !name.contains("monitor of")
                    && !name.contains("stereo mix")
                    && (!cfg!(windows) || (!name.contains(':') && !name.contains('='))),
                "select an explicit physical microphone"
            );
        }
        self.logs = directory.to_path_buf();
        Ok(())
    }
}

fn capture_command(config: &AudioRun, duration_ms: u64) -> Result<Command> {
    let mut ffmpeg = Command::new(
        config
            .ffmpeg
            .as_ref()
            .context("missing FFmpeg executable")?,
    );
    ffmpeg.args(["-hide_banner", "-nostdin", "-nostats"]);
    let profile = config.profile;
    match config.capture.as_ref().context("missing audio source")? {
        Source::Tone => {
            ffmpeg
                .args(["-f", "lavfi", "-i"])
                .arg(format!(
                    "sine=frequency=997:sample_rate=48000:samples_per_frame={}",
                    profile.samples()
                ))
                .args(["-af", "volume=0.25,arealtime"]);
        }
        Source::Silence => {
            ffmpeg
                .args(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"])
                .args(["-af", "arealtime"]);
        }
        Source::Microphone(_) => anyhow::bail!("physical microphones use Kyber avgrab directly"),
    }
    ffmpeg
        .args([
            "-map",
            "0:a:0",
            "-t",
            &format!("{duration_ms}ms"),
            "-ar",
            "48000",
            "-ac",
        ])
        .arg(profile.channels().to_string())
        .args([
            "-c:a",
            "pcm_f32le",
            "-enc_time_base",
            "1:48000",
            "-f",
            "nut",
            "-flush_packets",
            "1",
            "pipe:1",
        ]);
    Ok(ffmpeg)
}

pub(super) async fn publish(
    (track, endpoint): Outbound,
    config: AudioRun,
    duration_ms: u64,
    origin: Instant,
) -> Result<Observed> {
    ensure!(track == Track::Microphone, "expected microphone endpoint");
    let mut send = timeout(STARTUP_TIMEOUT, endpoint.ready())
        .await
        .context("timed out opening upstream microphone endpoint")?
        .context("open upstream microphone endpoint")?;
    let filename = if cfg!(windows) {
        "skyber-avconv-frame-probe.exe"
    } else {
        "skyber-avconv-frame-probe"
    };
    let encoder = std::env::current_exe()?.with_file_name(filename);
    let microphone = match config.capture.as_ref() {
        Some(Source::Microphone(name)) => Some(name.as_str()),
        _ => None,
    };
    ensure!(
        microphone.is_none() || duration_ms >= 2_000,
        "native microphone runs need at least 2 seconds for clean upstream Opus flush"
    );
    let (pcm_input, pcm_output) = if microphone.is_none() {
        let (input, output) = std::io::pipe().context("create synthetic PCM pipe")?;
        (Some(input), Some(output))
    } else {
        (None, None)
    };
    let mut avconv_command = Command::new(encoder);
    avconv_command.arg("--emit");
    if let Some(name) = microphone {
        avconv_command
            .args(["--native-microphone", name])
            .arg(duration_ms.to_string());
    } else {
        avconv_command.args(["--nut-audio"]);
    }
    avconv_command
        .arg(config.profile.channels().to_string())
        .arg(config.profile.bitrate().to_string())
        .arg(config.profile.frame_ms().to_string())
        .stdin(pcm_input.map_or(Stdio::null(), Stdio::from))
        .stdout(Stdio::piped())
        .stderr(std::fs::File::create(
            config.logs.join("avconv-audio.stderr"),
        )?)
        .kill_on_drop(true);
    let mut avconv = avconv_command
        .spawn()
        .context("start pinned Kyber microphone/Opus graph")?;
    let mut stdout = avconv.stdout.take().context("missing Opus record pipe")?;
    let mut capture = if microphone.is_none() {
        let mut command = capture_command(&config, duration_ms)?;
        command
            .stdin(Stdio::null())
            .stdout(Stdio::from(
                pcm_output.context("missing synthetic PCM pipe")?,
            ))
            .stderr(std::fs::File::create(
                config.logs.join("ffmpeg-audio.stderr"),
            )?)
            .kill_on_drop(true);
        match command.spawn() {
            Ok(child) => Some(child),
            Err(error) => {
                let _ = avconv.kill().await;
                return Err(error).context("start FFmpeg synthetic audio source");
            }
        }
    } else {
        None
    };
    for (name, id) in [
        ("ffmpeg", capture.as_ref().and_then(|child| child.id())),
        ("avconv", avconv.id()),
    ] {
        if let Some(id) = id {
            let marker = if microphone.is_some() {
                "SKYBER_AUDIO"
            } else {
                "SKYBER_HD"
            };
            eprintln!("{marker} child {name} {id}");
        }
    }
    let stream = async {
        let mut signature = [0; 8];
        timeout(STARTUP_TIMEOUT, stdout.read_exact(&mut signature))
            .await
            .context("timed out starting Opus graph")??;
        ensure!(&signature == b"SKYAVC01", "invalid Opus stream signature");
        let config_record = read_avconv_record(&mut stdout, STARTUP_TIMEOUT)
            .await?
            .context("missing Opus codec configuration")?;
        ensure!(
            config_record.kind == 1
                && config_record.pts_us == 0
                && !config_record.is_key
                && config_record.payload.len() >= 19
                && config_record.payload.starts_with(b"OpusHead")
                && config_record.payload[9] == config.profile.channels(),
            "invalid avconv Opus configuration"
        );
        timeout(
            HD_STALL_TIMEOUT,
            send.send(types::AVPacket::Codec(types::CodecPacket {
                header: types::CodecPacketHeader {
                    codec: codec(track),
                    rotation: 0,
                    frame_size: config.profile.samples(),
                },
            })),
        )
        .await??;
        timeout(
            HD_STALL_TIMEOUT,
            send.send(media(0, Bytes::from(config_record.payload), true, false)?),
        )
        .await??;
        let mut timing = Vec::new();
        let mut last_pts = 0;
        while let Some(record) = read_avconv_record(&mut stdout, HD_STALL_TIMEOUT).await? {
            ensure!(
                timing.len() < MAX_PACKETS && record.kind == 2 && record.pts_us > last_pts,
                "invalid or excess Opus packet"
            );
            last_pts = record.pts_us;
            let start = elapsed_micros(origin)?;
            timeout(
                SEND_BUDGET,
                send.send(media(
                    record.pts_us,
                    Bytes::from(record.payload),
                    false,
                    record.is_key,
                )?),
            )
            .await
            .context("Opus transport stalled; audio continuity lost")??;
            timing.push(TimingSample {
                packet_id_us: record.pts_us,
                transport_send_start_us: Some(start),
                transport_send_end_us: Some(elapsed_micros(origin)?),
                ..TimingSample::default()
            });
        }
        ensure!(!timing.is_empty(), "no encoded Opus packets");
        Ok::<_, anyhow::Error>(timing)
    };
    let result = tokio::try_join!(stream, async {
        if let Some(capture) = capture.as_mut() {
            ensure!(
                capture.wait().await?.success(),
                "FFmpeg synthetic source failed"
            );
        }
        Ok(())
    });
    if result.is_err() {
        if let Some(capture) = capture.as_mut() {
            let _ = capture.kill().await;
        }
        let _ = avconv.kill().await;
    }
    let (timing, ()) = result?;
    let status = timeout(HD_STALL_TIMEOUT, avconv.wait()).await;
    if status.is_err() {
        let _ = avconv.kill().await;
    }
    ensure!(
        status
            .context("timed out reaping Kyber Opus graph")??
            .success(),
        "Kyber Opus graph failed"
    );
    drop(send);
    Ok(Observed {
        track: track.label(),
        sent_packets: u32::try_from(timing.len())?,
        encoder_backend: Some("kyber-avconv-libopus"),
        timing_summary: timing_summary(&timing),
        timings: timing,
        ..Observed::default()
    })
}

#[cfg(feature = "upstream-vlc-player")]
#[derive(serde::Serialize)]
pub(super) struct PlaybackMetrics {
    playback_started: bool,
    stopped: bool,
    buffer_ms: u32,
    received_packets: usize,
    missing_samples: u64,
}

#[cfg(feature = "upstream-vlc-player")]
pub(super) async fn play(
    (track, endpoint): Inbound,
    config: AudioRun,
    origin: Instant,
) -> Result<Observed> {
    let (cancel, cancelled) = tokio::sync::oneshot::channel();
    let played = tokio::task::spawn_blocking(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        runtime.block_on(play_on_worker(track, endpoint, config, origin, cancelled))
    })
    .await
    .context("join Kyber VLC audio worker")?;
    drop(cancel);
    played
}

#[cfg(feature = "upstream-vlc-player")]
async fn play_on_worker(
    track: Track,
    endpoint: types::AudioClientEndpoint,
    config: AudioRun,
    origin: Instant,
    mut cancelled: tokio::sync::oneshot::Receiver<()>,
) -> Result<Observed> {
    use kymux::kycom::KyCom;
    use kyvlcplayer::{AudioConfig, Player, PlayerEvent};
    use std::sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    };

    const BUFFER_MS: u32 = 50;
    let kycom = KyCom::start_on_any_port(50_500..50_600)
        .await
        .context("start audio KyCom")?;
    let channel = kycom
        .register_channel()
        .context("register audio KyCom channel")?;
    let uri = channel.addr().url();
    let started = Arc::new(AtomicBool::new(false));
    let playing = Arc::clone(&started);
    let listener = Box::new(move |event| {
        if matches!(event, PlayerEvent::PlayerStarted) {
            playing.store(true, Ordering::Relaxed);
        }
    });
    let mut player = Player::new(listener, None, Some(BUFFER_MS), false)
        .context("create pinned Kyber VLC audio player")?;
    eprintln!("SKYBER_AUDIO VLC opening");
    player
        .play(
            None,
            Some(AudioConfig {
                uri,
                audio_buffer: BUFFER_MS,
            }),
        )
        .context("start pinned Kyber VLC audio player")?;
    eprintln!("SKYBER_AUDIO VLC requested");

    let forward = async {
        let mut receive = timeout(STARTUP_TIMEOUT, endpoint.ready())
            .await
            .context("timed out opening Kymux audio")??;
        let mut send = timeout(
            STARTUP_TIMEOUT,
            channel
                .into_endpoint::<types::ProtocolSend<types::AVPacket>>()
                .ready(),
        )
        .await
        .context("VLC did not open the local KyCom audio endpoint")??;
        let Some(codec_packet @ types::AVPacket::Codec(_)) =
            timeout(STARTUP_TIMEOUT, receive.recv())
                .await
                .context("timed out waiting for Opus codec header")??
        else {
            anyhow::bail!("missing upstream audio codec header");
        };
        if let types::AVPacket::Codec(header) = &codec_packet {
            ensure!(
                header.header.codec == codec(track)
                    && header.header.frame_size == config.profile.samples(),
                "incompatible upstream audio profile"
            );
        }
        timeout(HD_STALL_TIMEOUT, send.send(codec_packet)).await??;
        let Some(config_packet @ types::AVPacket::Media(_)) =
            timeout(STARTUP_TIMEOUT, receive.recv())
                .await
                .context("timed out waiting for Opus stream configuration")??
        else {
            anyhow::bail!("missing upstream Opus stream configuration");
        };
        if let types::AVPacket::Media(packet) = &config_packet {
            ensure!(
                packet.header.is_config
                    && packet.payload.starts_with(b"OpusHead")
                    && (19..=crate::MAX_CONFIG).contains(&packet.payload.len())
                    && packet.payload[9] == config.profile.channels(),
                "invalid upstream Opus stream configuration"
            );
        }
        timeout(HD_STALL_TIMEOUT, send.send(config_packet)).await??;
        let mut timings = Vec::new();
        let mut last_pts = 0;
        let mut missing_samples = 0_u64;
        while let Some(packet) = timeout(HD_STALL_TIMEOUT, receive.recv())
            .await
            .context("Kymux audio stalled")??
        {
            #[cfg(windows)]
            let mut clocked_pts = None;
            match &packet {
                types::AVPacket::Media(frame) => {
                    ensure!(
                        !frame.header.is_config
                            && !frame.payload.is_empty()
                            && frame.payload.len() <= crate::MAX_PACKET
                            && frame.header.pts > last_pts
                            && timings.len() < MAX_PACKETS,
                        "invalid or excess Opus receive packet"
                    );
                    last_pts = frame.header.pts;
                    timings.push(TimingSample {
                        packet_id_us: last_pts,
                        transport_receive_us: Some(elapsed_micros(origin)?),
                        ..TimingSample::default()
                    });
                    #[cfg(windows)]
                    {
                        clocked_pts = Some(last_pts);
                    }
                }
                types::AVPacket::Hole(gap) => {
                    missing_samples += u64::from(gap.header.missing_audio_samples)
                }
                _ => anyhow::bail!("unexpected packet on KyCom audio endpoint"),
            }
            timeout(SEND_BUDGET, send.send(packet))
                .await
                .context("KyCom audio forwarding stalled")??;
            #[cfg(windows)]
            if let Some(pts) = clocked_pts {
                eprintln!("SKYBER_AUDIO kycom {pts} {}", crate::qpc()?);
            }
        }
        // Allow VLC's audio buffer to drain before closing the local endpoint.
        tokio::time::sleep(Duration::from_millis(u64::from(BUFFER_MS) + 150)).await;
        ensure!(!timings.is_empty(), "VLC audio received no Opus packets");
        Ok::<_, anyhow::Error>((timings, missing_samples))
    };
    let result = tokio::select! {
        result = forward => result,
        _ = &mut cancelled => Err(anyhow::anyhow!("VLC audio playback cancelled")),
    };
    let stopped = timeout(Duration::from_secs(3), player.stop_async()).await;
    drop(player);
    drop(kycom);
    let (timings, missing_samples) = result?;
    stopped.context("timed out stopping VLC audio")??;
    ensure!(
        started.load(Ordering::Relaxed),
        "VLC audio did not report playback startup"
    );
    Ok(Observed {
        track: track.label(),
        decoder_backend: Some("kyvlcplayer-vlc"),
        received_packets: timings.len(),
        upstream_audio_metrics: Some(PlaybackMetrics {
            playback_started: true,
            stopped: true,
            buffer_ms: BUFFER_MS,
            received_packets: timings.len(),
            missing_samples,
        }),
        timing_summary: timing_summary(&timings),
        timings,
        ..Observed::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn opus_profile_derives_samples_per_packet() -> Result<()> {
        let default = OpusProfile::default();
        default.validate()?;
        assert_eq!(
            (default.channels(), default.bitrate(), default.samples()),
            (1, 64_000, 960)
        );
        let profile: OpusProfile =
            serde_json::from_str(r#"{"channels":2,"bitrate":96000,"frame_ms":10}"#)?;
        profile.validate()?;
        assert_eq!(profile.samples(), 480);
        assert!(
            OpusProfile {
                frame_ms: Some(100),
                ..default
            }
            .validate()
            .is_err()
        );
        Ok(())
    }

    #[test]
    fn rejects_nonphysical_capture_selectors() -> Result<()> {
        for name in [
            "default",
            "Stereo Mix",
            "alsa_output.sink.monitor",
            "device:video=test",
        ] {
            let mut input = AudioRun {
                capture: Some(Source::Microphone(name.to_owned())),
                ffmpeg: None,
                profile: OpusProfile::default(),
                logs: PathBuf::new(),
            };
            assert!(input.configure(Path::new("."), true).is_err(), "{name}");
        }
        Ok(())
    }

    #[test]
    fn native_microphone_does_not_require_ffmpeg() -> Result<()> {
        let mut input = AudioRun {
            capture: Some(Source::Microphone("Microphone Array".to_owned())),
            ffmpeg: None,
            profile: OpusProfile::default(),
            logs: PathBuf::new(),
        };
        input.configure(Path::new("."), true)?;
        Ok(())
    }

    #[test]
    fn synthetic_source_still_requires_ffmpeg() -> Result<()> {
        let mut input = AudioRun {
            capture: Some(Source::Tone),
            ffmpeg: None,
            profile: OpusProfile::default(),
            logs: PathBuf::new(),
        };
        assert!(input.configure(Path::new("."), true).is_err());
        Ok(())
    }
}
