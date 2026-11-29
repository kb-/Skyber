use std::{
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread::{self, JoinHandle},
    time::Duration,
};

use anyhow::{Context, Result, ensure};
use kymux::{kycom::KyCom, types::VideoClientEndpoint};
use serde::Serialize;
use tokio::runtime::Builder;

use crate::{MAX_HD_FRAMES, UpstreamVlcMetrics, qpc};

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum FrameStage {
    Received,
    Decoded,
    Displayed,
}

#[derive(Serialize)]
pub(super) struct FrameMetric {
    stage: FrameStage,
    pts_us: u64,
    player_timestamp: i64,
    callback_qpc: i64,
}

struct StderrLogger;

impl log::Log for StderrLogger {
    fn enabled(&self, _: &log::Metadata<'_>) -> bool {
        true
    }

    fn log(&self, record: &log::Record<'_>) {
        if self.enabled(record.metadata()) {
            eprintln!("[{}] {}", record.level(), record.args());
        }
    }

    fn flush(&self) {}
}

static VLC_LOGGER: StderrLogger = StderrLogger;

pub(super) async fn present(
    endpoint: VideoClientEndpoint,
    progress: &Path,
    duration_ms: u64,
) -> Result<UpstreamVlcMetrics> {
    let progress = progress.to_owned();
    let (cancel_on_drop, cancelled) = tokio::sync::oneshot::channel::<()>();
    let result = tokio::task::spawn_blocking(move || {
        let runtime = Builder::new_current_thread()
            .enable_all()
            .build()
            .context("create Kyber VLC player runtime")?;
        runtime.block_on(present_on_worker(
            endpoint,
            &progress,
            duration_ms,
            cancelled,
        ))
    })
    .await
    .context("join Kyber VLC player worker")?;
    drop(cancel_on_drop);
    result
}

async fn present_on_worker(
    endpoint: VideoClientEndpoint,
    progress: &Path,
    duration_ms: u64,
    mut cancelled: tokio::sync::oneshot::Receiver<()>,
) -> Result<UpstreamVlcMetrics> {
    use kyvlcplayer::{Player, PlayerEvent, PlayerMetric, VideoConfig, WindowHandle};

    let window = NativeVideoWindow::create()?;
    let kycom = KyCom::start_on_any_port(50_500..50_600)
        .await
        .context("start Kyber KyCom video forwarder")?;
    let uri = kycom
        .register_and_forward(endpoint)
        .context("register Kyber video endpoint with KyCom")?
        .url();
    eprintln!("SKYBER_KYBER_VLC_URI {uri}");
    let _ = log::set_logger(&VLC_LOGGER);
    log::set_max_level(log::LevelFilter::Debug);
    let (metric_tx, mut metric_rx) = tokio::sync::mpsc::channel(512);
    let overflow = Arc::new(AtomicBool::new(false));
    let callback_overflow = Arc::clone(&overflow);
    let listener = Box::new(move |event| match event {
        PlayerEvent::Metric { pts, ts, data, .. } => {
            let stage = match data {
                PlayerMetric::FrameReceived => Some(FrameStage::Received),
                PlayerMetric::FrameDecoded => Some(FrameStage::Decoded),
                PlayerMetric::FrameDisplayed => Some(FrameStage::Displayed),
                _ => None,
            };
            if let Some(stage) = stage {
                let metric = qpc().map(|callback_qpc| FrameMetric {
                    stage,
                    pts_us: pts,
                    player_timestamp: ts,
                    callback_qpc,
                });
                if metric_tx.try_send(metric).is_err() {
                    callback_overflow.store(true, Ordering::Relaxed);
                }
            }
        }
        other => eprintln!("SKYBER_KYBER_VLC_EVENT {other:?}"),
    });
    let mut player =
        Player::new(listener, Some(0), None, true).context("create pinned Kyber VLC player")?;
    player
        .play(
            Some(vec![VideoConfig {
                source_id: 1,
                software_decode: false,
                window_handle: WindowHandle::Win32(window.handle() as u64),
                uri,
                video_buffer: 0,
            }]),
            None,
        )
        .context("start pinned Kyber VLC video playback")?;

    let mut metrics = UpstreamVlcMetrics::default();
    let deadline = tokio::time::Instant::now() + Duration::from_millis(duration_ms + 3_000);
    let collect = async {
        while tokio::time::Instant::now() < deadline {
            ensure!(!window.is_closed(), "VLC preview window closed");
            ensure!(
                !overflow.load(Ordering::Relaxed),
                "VLC metric queue overflowed"
            );
            let poll = (tokio::time::Instant::now() + Duration::from_millis(100)).min(deadline);
            let event = tokio::select! {
                _ = &mut cancelled => anyhow::bail!("VLC presentation cancelled"),
                event = tokio::time::timeout_at(poll, metric_rx.recv()) => event,
            };
            match event {
                Ok(Some(metric)) => {
                    let metric = metric?;
                    ensure!(
                        metrics.events.len() < MAX_HD_FRAMES * 3,
                        "excess VLC metrics"
                    );
                    match metric.stage {
                        FrameStage::Received => metrics.received += 1,
                        FrameStage::Decoded => metrics.decoded += 1,
                        FrameStage::Displayed => {
                            metrics.displayed += 1;
                            if metrics.displayed == 1 {
                                std::fs::write(progress, b"displaying")
                                    .context("write VLC presentation progress marker")?;
                            }
                        }
                    }
                    metrics.events.push(metric);
                }
                Ok(None) => break,
                Err(_) => {}
            }
        }
        Ok::<_, anyhow::Error>(())
    }
    .await;
    let stopped = tokio::time::timeout(Duration::from_secs(3), player.stop_async()).await;
    drop(player);
    drop(kycom);
    drop(window);
    collect?;
    stopped
        .context("timed out stopping pinned Kyber VLC player")?
        .context("stop pinned Kyber VLC player")?;
    ensure!(
        !overflow.load(Ordering::Relaxed),
        "VLC metric queue overflowed"
    );
    metrics.stop_completed = true;
    ensure!(metrics.displayed > 0, "Kyber VLC displayed no frames");
    Ok(metrics)
}

struct NativeVideoWindow {
    handle: usize,
    thread: Option<JoinHandle<()>>,
}

impl NativeVideoWindow {
    fn create() -> Result<Self> {
        use std::sync::mpsc;

        let (tx, rx) = mpsc::sync_channel(1);
        let thread = thread::Builder::new()
            .name("skyber-kyber-vlc-window".into())
            .spawn(move || window_thread(tx))
            .context("start native video window thread")?;
        let handle = rx
            .recv_timeout(Duration::from_secs(5))
            .context("wait for native video window creation")??;
        Ok(Self {
            handle,
            thread: Some(thread),
        })
    }

    fn is_closed(&self) -> bool {
        self.thread
            .as_ref()
            .is_some_and(|thread| thread.is_finished())
    }

    fn handle(&self) -> usize {
        self.handle
    }
}

impl Drop for NativeVideoWindow {
    fn drop(&mut self) {
        if !self.is_closed() {
            unsafe {
                // SAFETY: this is the same-window-thread handle returned at creation.
                windows_sys::Win32::UI::WindowsAndMessaging::PostMessageW(
                    self.handle as _,
                    windows_sys::Win32::UI::WindowsAndMessaging::WM_CLOSE,
                    0,
                    0,
                );
            }
        }
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

fn window_thread(ready: mpsc::SyncSender<Result<usize>>) {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM},
        Graphics::Gdi::UpdateWindow,
        System::LibraryLoader::GetModuleHandleW,
        UI::WindowsAndMessaging::{
            CW_USEDEFAULT, CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW,
            RegisterClassW, SW_SHOW, ShowWindow, TranslateMessage, WM_DESTROY, WNDCLASSW,
            WS_OVERLAPPEDWINDOW,
        },
    };

    const CLASS_NAME: &[u16] = &[83, 107, 121, 98, 101, 114, 86, 108, 99, 87, 105, 110, 0];
    unsafe extern "system" fn window_proc(
        hwnd: HWND,
        message: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        if message == WM_DESTROY {
            unsafe {
                // SAFETY: called by Windows for this thread's top-level window.
                windows_sys::Win32::UI::WindowsAndMessaging::PostQuitMessage(0);
            }
            return 0;
        }
        unsafe {
            // SAFETY: all other messages are delegated to the system default procedure.
            DefWindowProcW(hwnd, message, wparam, lparam)
        }
    }

    unsafe {
        // SAFETY: this worker owns the Win32 window lifecycle and message loop.
        let instance: HINSTANCE = GetModuleHandleW(ptr::null());
        if instance.is_null() {
            let _ = ready.send(Err(anyhow::anyhow!("GetModuleHandleW failed")));
            return;
        }
        let class = WNDCLASSW {
            style: 0,
            lpfnWndProc: Some(window_proc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: instance,
            hIcon: ptr::null_mut(),
            hCursor: ptr::null_mut(),
            hbrBackground: ptr::null_mut(),
            lpszMenuName: ptr::null(),
            lpszClassName: CLASS_NAME.as_ptr(),
        };
        if RegisterClassW(&class) == 0 {
            let _ = ready.send(Err(anyhow::anyhow!("RegisterClassW failed")));
            return;
        }
        let hwnd = CreateWindowExW(
            0,
            CLASS_NAME.as_ptr(),
            "Skyber Kyber VLC presentation proof\0"
                .encode_utf16()
                .collect::<Vec<_>>()
                .as_ptr(),
            WS_OVERLAPPEDWINDOW,
            CW_USEDEFAULT,
            CW_USEDEFAULT,
            960,
            540,
            ptr::null_mut(),
            ptr::null_mut(),
            instance,
            ptr::null_mut(),
        );
        if hwnd.is_null() {
            let _ = ready.send(Err(anyhow::anyhow!("CreateWindowExW failed")));
            return;
        }
        ShowWindow(hwnd, SW_SHOW);
        UpdateWindow(hwnd);
        if ready.send(Ok(hwnd as usize)).is_err() {
            windows_sys::Win32::UI::WindowsAndMessaging::DestroyWindow(hwnd);
            return;
        }
        let mut message = std::mem::zeroed();
        while GetMessageW(&mut message, ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&message);
            DispatchMessageW(&message);
        }
    }
}
