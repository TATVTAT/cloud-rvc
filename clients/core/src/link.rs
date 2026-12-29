use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Notify;
use tokio::time::{sleep, timeout};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::{Error as WsError, Message};
use tokio_tungstenite::{client_async_tls_with_config, Connector};

use crate::protocol::{pack, unpack, FRAME, RATE, VERSION};
use crate::server::{NEW_CERTIFICATE, RELOGIN};
use crate::{tls, Error, Playout, Server, Settings};

const QUEUE: usize = 25; // 0.5 秒，超出后丢弃最旧的
const LEVEL_EVERY: usize = RATE / 20; // 50 ms
const LEVELS: usize = 100;
const QUIET_LIMIT: Duration = Duration::from_secs(8); // 服务器每秒发送一次状态

#[derive(Clone, Debug, Default, Serialize)]
pub struct Snapshot {
    pub connected: bool,
    pub message: String,
    /// 无法继续的原因，此时连接已结束。
    pub fatal: Option<String>,
    /// 登录信息已失效。
    pub relogin: bool,
    /// idle、loading、ready 或 failed。
    pub engine: String,
    pub engine_error: String,
    pub notice: String,
    pub infer_ms: f32,
    pub model: String,
    pub rtt_ms: Option<u32>,
    /// 从采集到播放的延迟，不含声卡缓冲。
    pub delay_ms: Option<u32>,
    pub underruns: u32,
    pub reconnects: u32,
}

#[derive(Default)]
struct Shared {
    snapshot: Mutex<Snapshot>,
    playout: Mutex<Playout>,
    settings: Mutex<Settings>,
    unsent: Mutex<VecDeque<(Vec<i16>, u64)>>,
    wake: Notify,
    changed: AtomicBool,
    connected: AtomicBool,
    burst: AtomicU64,
    captured: AtomicU64,
    /// 上次记录后麦克风的最大音量。
    heard: AtomicI32,
    levels: Mutex<Levels>,
    stop: Notify,
}

/// 麦克风和输出的音量，每 50 ms 一组。
#[derive(Default)]
struct Levels {
    pairs: VecDeque<[i32; 2]>,
    played: usize,
    peak: i32,
}

fn loudest(pcm: &[i16]) -> i32 {
    pcm.iter().map(|&s| (s as i32).abs()).max().unwrap_or(0)
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// 与服务器的连接，断线自动重连，释放时断开。
pub struct Client {
    shared: Arc<Shared>,
    thread: Option<JoinHandle<()>>,
}

impl Client {
    pub fn start(server: Server, settings: Settings, name: &str) -> std::io::Result<Self> {
        let shared = Arc::new(Shared::default());
        *lock(&shared.settings) = settings;
        lock(&shared.snapshot).message = "正在连接".into();
        let (inner, name) = (shared.clone(), name.to_string());
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let thread = std::thread::Builder::new()
            .name("cloud-rvc-net".into())
            .spawn(move || {
                runtime.block_on(async {
                    tokio::select! {
                        _ = run(&inner, server, &name) => {}
                        _ = inner.stop.notified() => {}
                    }
                });
                disconnect(&inner);
                runtime.shutdown_background();
            })?;
        Ok(Self {
            shared,
            thread: Some(thread),
        })
    }

    /// 送入一帧麦克风声音，未连接时丢弃。
    pub fn capture(&self, pcm: &[i16]) {
        debug_assert_eq!(pcm.len(), FRAME);
        let ts = self
            .shared
            .captured
            .fetch_add(FRAME as u64, Ordering::Relaxed);
        self.shared.heard.fetch_max(loudest(pcm), Ordering::Relaxed);
        if !self.shared.connected.load(Ordering::Acquire) {
            return;
        }
        {
            let mut queue = lock(&self.shared.unsent);
            if queue.len() >= QUEUE {
                queue.pop_front();
            }
            queue.push_back((pcm.to_vec(), ts));
        }
        self.shared.wake.notify_one();
    }

    /// 取出变声结果，没有时为静音。
    pub fn play(&self, out: &mut [i16]) {
        lock(&self.shared.playout).pull(out);
        let mut levels = lock(&self.shared.levels);
        levels.peak = levels.peak.max(loudest(out));
        levels.played += out.len();
        if levels.played >= LEVEL_EVERY {
            let pair = [
                self.shared.heard.swap(0, Ordering::Relaxed),
                std::mem::take(&mut levels.peak),
            ];
            levels.played %= LEVEL_EVERY;
            if levels.pairs.len() >= LEVELS {
                levels.pairs.pop_front();
            }
            levels.pairs.push_back(pair);
        }
    }

    /// 上次调用后的音量：[麦克风, 输出]。
    pub fn levels(&self) -> Vec<[i32; 2]> {
        lock(&self.shared.levels).pairs.drain(..).collect()
    }

    pub fn set(&self, settings: Settings) {
        *lock(&self.shared.settings) = settings;
        self.shared.changed.store(true, Ordering::Release);
        self.shared.wake.notify_one();
    }

    pub fn snapshot(&self) -> Snapshot {
        let mut s = lock(&self.shared.snapshot).clone();
        s.connected = self.shared.connected.load(Ordering::Acquire);
        let p = lock(&self.shared.playout);
        s.underruns = p.underruns;
        let captured = self.shared.captured.load(Ordering::Relaxed);
        s.delay_ms = p
            .position
            .map(|at| (captured.saturating_sub(at) * 1000 / RATE as u64) as u32);
        s
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        self.shared.stop.notify_one();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

enum End {
    /// 登录信息失效时停止，其他原因则重试。
    Lost(Error),
    Fatal(&'static str),
}

impl<T: Into<Error>> From<T> for End {
    fn from(reason: T) -> Self {
        End::Lost(reason.into())
    }
}

fn disconnect(shared: &Shared) {
    shared.connected.store(false, Ordering::Release);
    lock(&shared.unsent).clear();
    lock(&shared.playout).clear();
}

async fn run(shared: &Shared, mut server: Server, name: &str) {
    let mut delay = 0.5;
    loop {
        let started = Instant::now();
        let end = session(shared, &server, name).await;
        disconnect(shared);
        let lost = match end {
            End::Fatal(reason) => {
                lock(&shared.snapshot).fatal = Some(reason.into());
                return;
            }
            End::Lost(e) if e.stale && server.ssh.is_some() => match server.renew().await {
                Ok(()) => "正在连接".into(),
                Err(e) => e,
            },
            End::Lost(e) => e,
        };
        {
            let mut s = lock(&shared.snapshot);
            if lost.relogin {
                (s.fatal, s.relogin) = (Some(lost.message), true);
                return;
            }
            s.message = lost.message;
            s.reconnects += 1;
            s.rtt_ms = None;
        }
        if started.elapsed() > Duration::from_secs(30) {
            delay = 0.5;
        }
        sleep(Duration::from_secs_f32(delay)).await;
        delay = (delay * 2.0).min(10.0);
    }
}

async fn session(shared: &Shared, server: &Server, name: &str) -> End {
    if server.key.is_empty() {
        return Error::stale(RELOGIN).into();
    }
    let connect = async {
        let stream = server.reach(false).await?;
        let mut request = format!("wss://{}:{}/v1/stream", server.host, server.port)
            .into_client_request()
            .map_err(|_| End::Fatal("服务器地址不正确"))?;
        let bearer = format!("Bearer {}", server.key)
            .parse()
            .map_err(|_| Error::stale(RELOGIN))?;
        request.headers_mut().insert("Authorization", bearer);
        let (config, seen) = tls::config(Some(&server.pin));
        let tls = Connector::Rustls(Arc::new(config));
        client_async_tls_with_config(request, stream, None, Some(tls))
            .await
            .map_err(|e| match e {
                _ if seen.mismatch() => Error::stale(NEW_CERTIFICATE).into(),
                WsError::Http(r) if r.status() == 401 => Error::stale(RELOGIN).into(),
                WsError::Http(r) if r.status() == 404 => End::Fatal("服务端版本不兼容，请更新"),
                WsError::Http(r) => format!("服务器返回 {}", r.status().as_u16()).into(),
                e => format!("连接失败（{e}）").into(),
            })
    };
    // SSH 需要先登录，耗时更长。
    let limit = Duration::from_secs(if server.ssh.is_some() { 20 } else { 10 });
    let ws = match timeout(limit, connect).await {
        Ok(Ok((ws, _))) => ws,
        Ok(Err(end)) => return end,
        Err(_) => return "连接超时".into(),
    };
    let (mut sink, mut stream) = ws.split();

    let hello = json!({"type": "hello", "v": VERSION, "codec": "opus", "client": name});
    if sink.send(Message::text(hello.to_string())).await.is_err() {
        return "连接已断开".into();
    }
    let clock = Instant::now();
    let ready = Notify::new();

    let send = async {
        ready.notified().await;
        let mut encoder =
            opus::Encoder::new(RATE as u32, opus::Channels::Mono, opus::Application::Voip)
                .map_err(|e| format!("编码器错误（{e}）"))?;
        let _ = encoder.set_bitrate(opus::Bitrate::Bits(64_000));
        let (mut packet, mut seq, mut next_ping) = ([0u8; 1500], 0u32, Instant::now());
        let lost = |_| "连接已断开";
        loop {
            if shared.changed.swap(false, Ordering::AcqRel) {
                let text = set_message(&lock(&shared.settings));
                sink.send(Message::text(text)).await.map_err(lost)?;
            }
            if Instant::now() >= next_ping {
                next_ping = Instant::now() + Duration::from_secs(2);
                let ping = json!({"type": "ping", "t": clock.elapsed().as_millis() as u64});
                sink.send(Message::text(ping.to_string()))
                    .await
                    .map_err(lost)?;
            }
            let frame = lock(&shared.unsent).pop_front();
            let Some((pcm, ts)) = frame else {
                let _ = timeout(
                    next_ping.saturating_duration_since(Instant::now()),
                    shared.wake.notified(),
                )
                .await;
                continue;
            };
            let n = encoder
                .encode(&pcm, &mut packet)
                .map_err(|e| format!("编码失败（{e}）"))?;
            sink.send(Message::binary(pack(seq, ts, &packet[..n])))
                .await
                .map_err(lost)?;
            seq = seq.wrapping_add(1);
        }
        #[allow(unreachable_code)]
        Ok::<(), End>(())
    };

    let receive = async {
        let mut decoder = match opus::Decoder::new(RATE as u32, opus::Channels::Mono) {
            Ok(d) => d,
            Err(e) => return format!("解码器错误（{e}）").into(),
        };
        loop {
            let message = match timeout(QUIET_LIMIT, stream.next()).await {
                Err(_) => return "服务器没有响应".into(),
                Ok(None) | Ok(Some(Err(_))) => return "连接已断开".into(),
                Ok(Some(Ok(m))) => m,
            };
            match message {
                Message::Binary(data) => {
                    let Some(audio) = unpack(&data) else { continue };
                    let mut pcm = vec![0i16; FRAME];
                    // 静音包也要解码，保持解码器状态连续。
                    match decoder.decode(audio.payload, &mut pcm, false) {
                        Ok(FRAME) => {}
                        _ => return "音频格式不正确".into(),
                    }
                    if audio.muted {
                        pcm.fill(0);
                    }
                    let burst = shared.burst.load(Ordering::Relaxed) as usize;
                    lock(&shared.playout).push(pcm, audio.ts, burst);
                }
                Message::Text(text) => {
                    let Ok(info) = serde_json::from_str::<Value>(&text) else {
                        continue;
                    };
                    if control(shared, &info, clock) {
                        shared.changed.store(true, Ordering::Release);
                        ready.notify_one();
                    }
                }
                Message::Close(frame) => {
                    return match frame.map(|f| u16::from(f.code)) {
                        Some(4001) => End::Fatal("已在其他设备上连接"),
                        Some(4002) => End::Fatal("服务端版本不兼容，请更新"),
                        Some(4003) => Error::stale(RELOGIN).into(),
                        _ => "连接已断开".into(),
                    }
                }
                _ => {}
            }
        }
    };

    tokio::pin!(receive);
    tokio::select! {
        end = &mut receive => end,
        end = send => {
            // 发送失败通常是服务器已关闭连接，再读一次关闭原因。
            let end = end.err().unwrap_or_else(|| "连接已断开".into());
            timeout(Duration::from_millis(500), receive).await.unwrap_or(end)
        }
    }
}

fn set_message(settings: &Settings) -> String {
    let mut m = json!({"type": "set", "params": settings.params});
    if !settings.model.is_empty() {
        m["model"] = json!(settings.model);
        m["index"] = json!(settings.index);
    }
    m.to_string()
}

#[derive(Deserialize)]
#[serde(default)]
#[derive(Default)]
struct Status {
    engine: String,
    error: String,
    notice: String,
    infer_ms: f32,
    model: String,
}

/// 处理控制消息，返回 true 表示可以开始发送音频。
fn control(shared: &Shared, info: &Value, clock: Instant) -> bool {
    let kind = info["type"].as_str().unwrap_or("");
    let mut s = lock(&shared.snapshot);
    match kind {
        "pong" => {
            if let Some(t) = info["t"].as_u64() {
                s.rtt_ms = Some((clock.elapsed().as_millis() as u64).saturating_sub(t) as u32);
            }
        }
        "error" => {
            s.notice = info["message"]
                .as_str()
                .unwrap_or("设置被服务器拒绝")
                .into()
        }
        "ready" | "status" | "set_ok" => {
            let Ok(status) = Status::deserialize(info) else {
                return false;
            };
            if let Some(ms) = info["params"]["block_ms"].as_u64() {
                shared
                    .burst
                    .store(ms * RATE as u64 / 1000, Ordering::Relaxed);
            }
            s.engine = status.engine;
            s.engine_error = status.error;
            s.infer_ms = status.infer_ms;
            s.model = status.model;
            // 设置被拒绝的提示保留到下一次设置成功。
            if kind != "status" || !status.notice.is_empty() {
                s.notice = status.notice;
            }
            if kind == "ready" {
                s.message = "已连接".into();
                shared.connected.store(true, Ordering::Release);
                return true;
            }
        }
        _ => {}
    }
    false
}
