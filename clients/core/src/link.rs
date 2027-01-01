use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicI32, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Notify;
use tokio::time::{sleep, timeout};

use crate::protocol::{pack, unpack, FRAME, RATE, SPACING, VERSION};
use crate::server::RELOGIN;
use crate::transport::{self, Gone, Incoming};
use crate::{Error, Playout, Server, Settings};

const QUEUE: usize = 25; // 0.5 秒，超出后丢弃最旧的
const LEVEL_EVERY: usize = RATE / 20; // 50 ms
const LEVELS: usize = 100;
/// 输出超过这么久没有取走声音，视为已停住。
const STUCK: u64 = RATE as u64 / 2;
const QUIET_LIMIT: Duration = Duration::from_secs(8); // 服务器每秒发送一次状态
const GOODBYE: Duration = Duration::from_millis(300);
const FULL: &str = "人数已满";
/// 丢包时最多由 Opus 补出的包数，更长时静音。
const CONCEAL: u64 = 5;
/// 10 秒内没有补回的包达到 100 个（两个方向共约 1000 个）时，改用 WebSocket。
/// 丢包较少时 QUIC 仍然更好。每秒最多计 25 个，避免短暂中断触发。
const LOSSY: (u64, usize) = (100, 10);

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
    /// 推理速度低于实时。
    pub slow: bool,
    pub model: String,
    /// QUIC 或 WebSocket。
    pub protocol: &'static str,
    pub rtt_ms: Option<u32>,
    /// 从说话到播放的延迟，不含声卡缓冲。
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
    /// 正在结束，需要先通知服务器让出名额。
    leaving: AtomicBool,
    burst: AtomicU64,
    /// 服务器处理声音时额外增加的延迟，毫秒。
    lag: AtomicU32,
    captured: AtomicU64,
    /// 上次取走声音时的采集位置。
    pulled: AtomicU64,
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

impl Levels {
    fn add(&mut self, pair: [i32; 2]) {
        if self.pairs.len() >= LEVELS {
            self.pairs.pop_front();
        }
        self.pairs.push_back(pair);
    }
}

impl Shared {
    /// 输出已停住：应用打开了虚拟麦克风，但还没有开始录音。
    fn stuck(&self) -> bool {
        let captured = self.captured.load(Ordering::Relaxed);
        captured.saturating_sub(self.pulled.load(Ordering::Relaxed)) > STUCK
    }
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
                        _ = async {
                            inner.stop.notified().await;
                            if inner.connected.load(Ordering::Acquire) {
                                inner.leaving.store(true, Ordering::Release);
                                inner.wake.notify_one();
                                sleep(GOODBYE).await;
                            }
                        } => {}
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
        // 输出停住时仍显示麦克风的音量
        if ts % (LEVEL_EVERY as u64) < FRAME as u64 && self.shared.stuck() {
            let heard = self.shared.heard.swap(0, Ordering::Relaxed);
            lock(&self.shared.levels).add([heard, 0]);
        }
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
        {
            let mut playout = lock(&self.shared.playout);
            // 停住期间积压的声音和到达时间都已过时，继续使用会让延迟偏高
            if self.shared.stuck() {
                playout.clear();
            }
            let captured = self.shared.captured.load(Ordering::Relaxed);
            self.shared.pulled.store(captured, Ordering::Relaxed);
            playout.pull(out);
        }
        let mut levels = lock(&self.shared.levels);
        levels.peak = levels.peak.max(loudest(out));
        levels.played += out.len();
        if levels.played >= LEVEL_EVERY {
            let pair = [
                self.shared.heard.swap(0, Ordering::Relaxed),
                std::mem::take(&mut levels.peak),
            ];
            levels.played %= LEVEL_EVERY;
            levels.add(pair);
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
            .filter(|_| !self.shared.stuck())
            .map(|at| (captured.saturating_sub(at) * 1000 / RATE as u64) as u32)
            .map(|ms| ms + self.shared.lag.load(Ordering::Relaxed));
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

pub(crate) enum End {
    /// 登录信息失效时停止，其他原因则重试。
    Lost(Error),
    /// UDP 丢包严重，改用 WebSocket。
    Lossy,
    Full,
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
    server.identify();
    let (mut delay, mut joined) = (0.5, false);
    let mut udp = 2; // 短时间内断开两次后，只使用 WebSocket
    loop {
        let started = Instant::now();
        let mut quic = false;
        let end = session(shared, &server, name, udp > 0, &mut quic).await;
        joined |= shared.connected.load(Ordering::Acquire);
        disconnect(shared);
        if shared.leaving.load(Ordering::Acquire) {
            return;
        }
        if quic && !matches!(end, End::Full) {
            let steady = started.elapsed() > Duration::from_secs(300);
            udp = if steady { 1 } else { udp - 1 };
        } else if udp == 0 && started.elapsed() > Duration::from_secs(60) {
            udp = 1; // 断线后网络可能已更换，再试一次
        }
        let lost = match end {
            End::Lossy => {
                udp = 0;
                lock(&shared.snapshot).message = "正在切换连接方式".into();
                continue;
            }
            End::Fatal(reason) => {
                lock(&shared.snapshot).fatal = Some(reason.into());
                return;
            }
            End::Lost(e) if e.stale && server.ssh.is_some() => match server.renew().await {
                Ok(()) => "正在连接".into(),
                Err(e) => e,
            },
            // 断线后名额被占用时等待空位，不会占用其他客户端的名额。
            End::Full if joined => {
                delay = 2.0;
                FULL.into()
            }
            End::Full => {
                lock(&shared.snapshot).fatal = Some(FULL.into());
                return;
            }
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

async fn session(shared: &Shared, server: &Server, name: &str, udp: bool, quic: &mut bool) -> End {
    if server.key.is_empty() {
        return Error::stale(RELOGIN).into();
    }
    // SSH 需要先登录，耗时更长。
    let limit = Duration::from_secs(if server.ssh.is_some() { 20 } else { 10 });
    let (mut sender, mut receiver) = match timeout(limit, transport::open(server, udp)).await {
        Ok(Ok(link)) => link,
        Ok(Err(end)) => return end,
        Err(_) => return "连接超时".into(),
    };
    *quic = sender.quic();
    let quic = *quic;

    let mut hello =
        json!({"type": "hello", "v": VERSION, "codec": "opus", "client": name, "id": server.id});
    if quic {
        hello["key"] = json!(server.key);
    }
    if sender.text(hello.to_string()).await.is_err() {
        return "连接已断开".into();
    }
    lock(&shared.snapshot).protocol = if quic { "QUIC" } else { "WebSocket" };
    let clock = Instant::now();
    let ready = Notify::new();
    let known = Mutex::new(Vec::new()); // 服务器支持的参数

    let send = async {
        ready.notified().await;
        let mut encoder =
            opus::Encoder::new(RATE as u32, opus::Channels::Mono, opus::Application::Voip)
                .map_err(|e| format!("编码器错误（{e}）"))?;
        let _ = encoder.set_bitrate(opus::Bitrate::Bits(64_000));
        let (mut packet, mut seq, mut next_ping) = ([0u8; 1500], 0u32, Instant::now());
        let lost = |_: Gone| "连接已断开";
        loop {
            if shared.leaving.load(Ordering::Acquire) {
                sender.close().await;
                std::future::pending::<()>().await; // 等待服务器确认
            }
            if shared.changed.swap(false, Ordering::AcqRel) {
                let text = set_message(&lock(&shared.settings), &lock(&known));
                sender.text(text).await.map_err(lost)?;
            }
            if Instant::now() >= next_ping {
                next_ping = Instant::now() + Duration::from_secs(2);
                let ping = json!({"type": "ping", "t": clock.elapsed().as_millis() as u64});
                sender.text(ping.to_string()).await.map_err(lost)?;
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
            let audio = pack(seq, ts, &packet[..n]);
            sender.audio(audio).await.map_err(lost)?;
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
        let mut expected = None;
        let (mut missing, mut losses) = (0, VecDeque::new());
        loop {
            let message = match timeout(QUIET_LIMIT, receiver.next()).await {
                Err(_) => return "服务器没有响应".into(),
                Ok(message) => message,
            };
            match message {
                Incoming::Audio(data) => {
                    let Some(audio) = unpack(&data) else { continue };
                    let mut burst = shared.burst.load(Ordering::Relaxed) as usize;
                    if quic {
                        // 各包错开发送，后面的包到得更晚，但仍早于播放时间
                        burst -= (burst / FRAME).saturating_sub(1) * SPACING;
                    }
                    let mut pcm = vec![0i16; FRAME];
                    let lost = expected.map_or(0, |at| audio.ts.saturating_sub(at) / FRAME as u64);
                    for i in 0..lost.min(CONCEAL) {
                        if decoder.decode(&[], &mut pcm, false).is_ok() {
                            let ts = audio.ts - (lost - i) * FRAME as u64;
                            lock(&shared.playout).conceal(pcm.clone(), ts);
                        }
                    }
                    expected = Some(audio.ts + FRAME as u64);
                    // 静音包也要解码，保持解码器状态连续。
                    match decoder.decode(audio.payload, &mut pcm, false) {
                        Ok(FRAME) => {}
                        _ => return "音频格式不正确".into(),
                    }
                    if audio.muted {
                        pcm.fill(0);
                    }
                    lock(&shared.playout).push(pcm, audio.ts, burst);
                }
                Incoming::Text(text) => {
                    let Ok(info) = serde_json::from_str::<Value>(&text) else {
                        continue;
                    };
                    if control(shared, &info, clock, quic) {
                        if let Some(params) = info["params"].as_object() {
                            *lock(&known) = params.keys().cloned().collect();
                        }
                        shared.changed.store(true, Ordering::Release);
                        ready.notify_one();
                    }
                    if quic && info["type"] == "status" {
                        let total = receiver.lost() + info["lost"].as_u64().unwrap_or(0);
                        losses.push_back(total.saturating_sub(missing).min(25));
                        missing = total;
                        if losses.len() > LOSSY.1 {
                            losses.pop_front();
                        }
                        if losses.iter().sum::<u64>() >= LOSSY.0 {
                            return End::Lossy;
                        }
                    }
                }
                Incoming::Closed(code) => {
                    return match code {
                        Some(4001) => End::Fatal("已在其他设备上连接"),
                        Some(4002) => End::Fatal("服务端版本不兼容，请更新"),
                        Some(4003) => Error::stale(RELOGIN).into(),
                        Some(4004) => End::Full,
                        _ => "连接已断开".into(),
                    }
                }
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

/// `known` 是服务器支持的参数，旧版服务端会拒绝不认识的参数。
fn set_message(settings: &Settings, known: &[String]) -> String {
    let mut m = json!({"type": "set", "params": settings.params});
    if let Some(params) = m["params"].as_object_mut() {
        params.retain(|name, _| known.contains(name));
    }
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
    slow: bool,
    lag_ms: u32,
    model: String,
}

/// 处理控制消息，返回 true 表示可以开始发送音频。
fn control(shared: &Shared, info: &Value, clock: Instant, quic: bool) -> bool {
    let kind = info["type"].as_str().unwrap_or("");
    let mut s = lock(&shared.snapshot);
    match kind {
        "pong" => {
            if let Some(t) = info["t"].as_u64() {
                let rtt = (clock.elapsed().as_millis() as u64).saturating_sub(t) as u32;
                s.rtt_ms = Some(rtt);
                if !quic {
                    lock(&shared.playout).set_rtt(rtt); // TCP 丢包后需要等待重传
                }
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
            shared.lag.store(status.lag_ms, Ordering::Relaxed);
            s.engine = status.engine;
            s.engine_error = status.error;
            s.infer_ms = status.infer_ms;
            s.slow = status.slow;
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
