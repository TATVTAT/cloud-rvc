use std::io::ErrorKind;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use cloud_rvc_core::{
    login, use_english, Client, Error, Params, Server, Settings, Snapshot, Uploads,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::bridge::{java, lock, Bridge, Recorder, Source};
use crate::notice::{self, Event, View};
use crate::{control, data_dir, page};

#[derive(Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Config {
    /// 包含服务器密钥和 SSH 密码，目录仅 root 可读。
    server: Option<Server>,
    apps: Vec<String>,
    settings: Settings,
    recorder: Recorder,
    /// 运行时显示常驻通知。
    notice: bool,
    /// 不记录日志。
    silent: bool,
    /// 清空日志时最近一条服务端错误的时间，此前的不再显示。
    cleared: f64,
}

/// 界面可修改的设置，不含登录信息。
#[derive(Deserialize)]
struct Choices {
    apps: Vec<String>,
    settings: Settings,
    recorder: Option<Recorder>,
    notice: Option<bool>,
    silent: Option<bool>,
}

/// 保存运行状态，供重启后的 worker 接管。
#[derive(Default, Serialize, Deserialize)]
struct Session {
    boot: String,
    converting: bool,
    bridges: Vec<u32>,
}

/// 两个虚拟麦克风进程：一个在用，一个备用。前者意外退出时由备用进程输出静音。
struct Pair {
    apps: Vec<String>,
    active: Bridge,
    standby: Option<Bridge>,
}

#[derive(Default)]
pub struct Worker {
    config: Config,
    source: Source,
    pair: Option<Pair>,
    converting: bool,
    fatal: Option<Snapshot>,
    /// 两个进程都已失效，正在重试。
    lost: Option<String>,
    /// 部分应用没有切换到虚拟麦克风，正在重试。
    missed: Option<String>,
    retry: Option<Instant>,
    /// 上一个 worker 留下的进程，仍在输出静音。
    orphans: Vec<u32>,
    closing: bool,
    logged: String,
    /// 开始变声的时间，Unix 毫秒。
    since: u64,
    /// 在通知中修改设置的次数，界面据此重新读取设置。
    edits: u32,
    pub notice_error: Option<String>,
    /// 通知线程，状态变化时告知。
    events: Option<mpsc::Sender<Event>>,
}

/// 开机时运行：清除模块列表中上次的状态。
pub fn boot() {
    choose_language();
    let config: Config = load("config.json").unwrap_or_default();
    notice::describe(&View {
        server: config.server.is_some(),
        ..Default::default()
    });
}

/// 系统语言不是中文时，通知和模块说明显示英文。
fn choose_language() {
    let property = |name| {
        let out = Command::new("/system/bin/getprop").arg(name).output();
        out.map(|out| String::from_utf8_lossy(&out.stdout).into_owned())
            .unwrap_or_default()
    };
    let language = std::env::var("CLOUD_RVC_LANGUAGE").unwrap_or_else(|_| {
        // 前者在用户更改过语言后才有
        property("persist.sys.locale") + property("ro.product.locale").as_str()
    });
    use_english(!language.trim_start().starts_with("zh"));
}

/// 替换麦克风失败后重试的间隔。
const RETRY: Duration = Duration::from_secs(5);

/// 没有替换麦克风，也没有请求时，过这段时间退出。
fn idle_limit() -> Duration {
    let seconds = std::env::var("CLOUD_RVC_IDLE").ok();
    Duration::from_secs(seconds.and_then(|s| s.parse().ok()).unwrap_or(30))
}

pub fn run() {
    control::log_panics();
    choose_language();
    let _ = std::fs::write(
        data_dir().join("worker.pid"),
        std::process::id().to_string(),
    );
    let mut worker = Worker {
        config: load("config.json").unwrap_or_default(),
        ..Default::default()
    };
    worker.resume();
    let (events, inbox) = mpsc::channel();
    worker.events = Some(events.clone());
    let worker = Arc::new(Mutex::new(worker));
    let (watched, shown) = (worker.clone(), worker.clone());
    let (uploads, watches) = (Uploads::default(), Arc::default());
    // 正在处理的请求数，最近一次处理完的时间。
    let requests = Arc::new(Mutex::new((0, Instant::now())));
    let (pending, sending, limit) = (requests.clone(), uploads.clone(), idle_limit());
    std::thread::spawn(move || loop {
        // 没有替换麦克风时不需要频繁检查。
        let running = lock(&watched).running();
        std::thread::sleep(Duration::from_millis(if running { 20 } else { 500 }));
        lock(&watched).check();
        let (count, last) = *lock(&pending);
        if count == 0 && last.elapsed() > limit && !sending.status().active {
            let mut worker = lock(&watched);
            if !worker.running() {
                worker.closing = true;
                notice::describe(&worker.view());
                std::process::exit(0);
            }
        }
    });
    std::thread::spawn(move || notice::run(shown, events, inbox));
    let served = control::serve(move |request, send| {
        lock(&requests).0 += 1;
        let quit = answer(&worker, &uploads, &watches, request, send);
        let mut requests = lock(&requests);
        *requests = (requests.0 - 1, Instant::now());
        quit
    });
    control::log(format!("control: {served:?}"));
    std::process::exit(1);
}

/// 处理一个请求，返回 true 时退出。
fn answer(
    worker: &Arc<Mutex<Worker>>,
    uploads: &Uploads,
    watches: &Arc<AtomicU64>,
    request: Value,
    send: control::Send,
) -> bool {
    if request["cmd"] == "watch" {
        watch(worker, uploads, watches, send);
        return false;
    }
    let quit = request["cmd"] == "quit";
    if quit {
        lock(worker).closing = true;
    }
    let answer = match online(worker, uploads, &request) {
        Some(result) => result.map_err(|e| json!(e)),
        None if request["cmd"] == "status" => Ok(status(worker, uploads)),
        None => lock(worker).handle(request).map_err(|e| json!(e)),
    };
    if quit {
        notice::describe(&lock(worker).view());
    }
    send(&answer.unwrap_or_else(|e| json!({ "error": e })));
    quit
}

fn status(worker: &Mutex<Worker>, uploads: &Uploads) -> Value {
    let mut status = lock(worker).status();
    status["upload"] = json!(uploads.status());
    status
}

/// 向页面持续推送状态，一分钟后结束，由页面重新发起；有新页面时结束旧推送。
fn watch(
    worker: &Arc<Mutex<Worker>>,
    uploads: &Uploads,
    watches: &Arc<AtomicU64>,
    send: control::Send,
) {
    let mine = watches.fetch_add(1, Relaxed) + 1;
    let (answers, server_state) = mpsc::channel();
    let (asking, sending, count) = (worker.clone(), uploads.clone(), watches.clone());
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(5));
        if count.load(Relaxed) != mine {
            return;
        }
        let address = || lock(&asking).config.server.as_ref().map(Server::address);
        let asked = address();
        // 变声时由音频连接反映服务器状态。
        if asked.is_none() || lock(&asking).converting || sending.status().active {
            continue;
        }
        let answer = with_server(&asking, Server::state).unwrap_or_else(|e| json!({ "error": e }));
        if asked == address() && answers.send(answer).is_err() {
            return;
        }
    });
    let end = Instant::now() + Duration::from_secs(60);
    while watches.load(Relaxed) == mine && Instant::now() < end {
        if !send(&json!({ "status": status(worker, uploads) }))
            || !server_state
                .try_iter()
                .all(|s| send(&json!({ "server": s })))
        {
            break;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    let _ = watches.compare_exchange(mine, mine + 1, Relaxed, Relaxed);
}

/// 请求服务器，登录信息更新后保存。
pub fn with_server<T>(
    worker: &Mutex<Worker>,
    work: impl FnOnce(&mut Server) -> Result<T, Error>,
) -> Result<T, Error> {
    let saved = lock(worker).config.server.clone();
    let mut server = saved
        .clone()
        .ok_or_else(|| Error::relogin("请先连接服务器"))?;
    let result = work(&mut server);
    let mut worker = lock(worker);
    // 期间可能已更换服务器。
    if worker.config.server == saved && saved.as_ref() != Some(&server) {
        worker.config.server = Some(server);
        save("config.json", &worker.config)?;
    }
    result
}

/// 耗时的请求，不能占用 worker 的锁。
fn online(
    worker: &Mutex<Worker>,
    uploads: &Uploads,
    request: &Value,
) -> Option<Result<Value, Error>> {
    let text = |name: &str| request[name].as_str().unwrap_or("").to_string();
    let done = |_| json!(null);
    Some(match request["cmd"].as_str().unwrap_or("") {
        "login" => {
            let known = lock(worker).config.server.clone();
            serde_json::from_value(request["form"].clone())
                .map_err(|e| Error::from(e.to_string()))
                .and_then(|form| login(&form, known.as_ref()))
                .and_then(|server| Ok(lock(worker).set_server(server)?))
                .map(done)
        }
        "server_state" => with_server(worker, Server::state),
        "delete_file" => with_server(worker, |s| s.delete(&text("name"))).map(done),
        "service" => with_server(worker, |s| s.service(&text("action"))).map(done),
        "reset" => {
            uploads.cancel();
            lock(worker).reset().map(done).map_err(Error::from)
        }
        // 使用系统文件选择器时，由页面发送文件内容。
        "receive" => with_server(worker, |s| Ok(s.clone())).and_then(|server| {
            let names: Vec<String> = serde_json::from_value(request["files"].clone())
                .map_err(|e| Error::from(e.to_string()))?;
            let (url, files) = page::receive(names).map_err(|e| e.to_string())?;
            uploads.start(server, files)?;
            Ok(json!(url))
        }),
        "downloads" => Ok(json!(downloads())),
        "effects" => Ok(effects()),
        "upload" => with_server(worker, |s| Ok(s.clone())).and_then(|server| {
            let wanted = request["files"].as_array().cloned().unwrap_or_default();
            // 只能上传列表中的文件。
            let files: Vec<PathBuf> = downloads()
                .into_iter()
                .filter(|f| wanted.contains(&f["name"]))
                .filter_map(|f| Some(downloads_dir().join(f["name"].as_str()?)))
                .collect();
            if files.is_empty() {
                return Err("文件不存在".into());
            }
            uploads.start(server, files.into_iter().map(Into::into).collect())?;
            Ok(json!(true))
        }),
        "upload_cancel" => {
            uploads.cancel();
            Ok(json!(null))
        }
        _ => return None,
    })
}

/// 系统声明支持的录音处理，无法识别时为 null。
fn effects() -> Value {
    let found = java(0, &["effects"])
        .output()
        .ok()
        .and_then(|out| serde_json::from_slice(&out.stdout).ok())
        .unwrap_or_default();
    control::log(format!("recording effects: {found}"));
    found
}

fn downloads_dir() -> PathBuf {
    std::env::var_os("CLOUD_RVC_DOWNLOADS").map_or("/data/media/0/Download".into(), PathBuf::from)
}

/// “下载”文件夹里的模型文件。
fn downloads() -> Vec<Value> {
    let mut found: Vec<Value> = std::fs::read_dir(downloads_dir())
        .into_iter()
        .flatten()
        .flatten()
        .filter_map(|entry| {
            let (name, meta) = (
                entry.file_name().into_string().ok()?,
                entry.metadata().ok()?,
            );
            let lower = name.to_lowercase();
            let wanted = meta.is_file()
                && !name.starts_with('.')
                && (lower.ends_with(".pth") || lower.ends_with(".index"));
            wanted.then(|| json!({ "name": name, "size": meta.len() }))
        })
        .collect();
    found.sort_by_key(|f| f["name"].as_str().unwrap_or("").to_lowercase());
    found
}

fn load<T: for<'a> Deserialize<'a>>(name: &str) -> Option<T> {
    serde_json::from_slice(&std::fs::read(data_dir().join(name)).ok()?).ok()
}

fn save(name: &str, value: &impl Serialize) -> Result<(), String> {
    let (path, temp) = (
        data_dir().join(name),
        data_dir().join(format!("{name}.tmp")),
    );
    std::fs::write(&temp, serde_json::to_vec(value).unwrap())
        .and_then(|_| std::fs::rename(temp, path))
        .map_err(|e| format!("无法保存设置：{e}"))
}

pub fn silent() -> bool {
    load::<Config>("config.json").is_some_and(|config| config.silent)
}

/// 手机重启后会变化，用于判断旧进程号是否有效。
fn boot_id() -> String {
    std::fs::read_to_string("/proc/sys/kernel/random/boot_id")
        .unwrap_or_default()
        .trim()
        .into()
}

impl Worker {
    fn handle(&mut self, request: Value) -> Result<Value, String> {
        match request["cmd"].as_str().unwrap_or("") {
            "get_config" => Ok(json!({
                "way": self.config.server.as_ref().map_or("password", Server::way),
                "address": self.config.server.as_ref().map(Server::address),
                "apps": self.config.apps,
                "settings": self.config.settings,
                "defaults": Params::default(),
                "recorder": self.config.recorder,
                "notice": self.config.notice,
                "silent": self.config.silent,
                "cleared": self.config.cleared,
                "version": env!("CARGO_PKG_VERSION"),
            })),
            "set_config" => {
                let choices: Choices =
                    serde_json::from_value(request["config"].clone()).map_err(|e| e.to_string())?;
                self.set_config(Config {
                    server: self.config.server.clone(),
                    apps: choices.apps,
                    settings: choices.settings,
                    recorder: choices.recorder.unwrap_or(self.config.recorder),
                    notice: choices.notice.unwrap_or(self.config.notice),
                    silent: choices.silent.unwrap_or(self.config.silent),
                    cleared: self.config.cleared,
                })?;
                Ok(json!(null))
            }
            "clear_log" => {
                control::clear_log().map_err(|e| format!("无法清空日志：{e}"))?;
                let last = request["last"].as_f64().unwrap_or_default();
                self.config.cleared = self.config.cleared.max(last);
                save("config.json", &self.config)?;
                Ok(json!(null))
            }
            "start" => self.start().map(|_| json!(null)),
            "stop" => {
                self.stop();
                Ok(json!(null))
            }
            "quit" => {
                self.quit();
                Ok(json!(null))
            }
            "apps" => {
                let list = java(0, &["apps"])
                    .output()
                    .map_err(|e| format!("无法读取应用列表：{e}"))?;
                let text = String::from_utf8_lossy(&list.stdout);
                let apps: Vec<Value> = text
                    .lines()
                    .filter_map(|line| {
                        let mut part = line.split('\t');
                        Some(json!({ "id": part.next()?, "name": part.next()?, "system": part.next()? == "1" }))
                    })
                    .collect();
                if apps.is_empty() {
                    Err("无法读取应用列表".into())
                } else {
                    Ok(json!(apps))
                }
            }
            _ => Err("未知命令".into()),
        }
    }

    fn snapshot(&self) -> Option<Snapshot> {
        match &self.fatal {
            Some(s) => Some(s.clone()),
            None => lock(&self.source).as_ref().map(|c| c.snapshot()),
        }
    }

    /// 应用已切换到虚拟麦克风，包括停止变声后保持静音。
    fn running(&self) -> bool {
        self.pair.is_some() || self.lost.is_some()
    }

    fn audio_error(&self) -> Option<String> {
        let active = self.pair.as_ref().and_then(|p| p.active.state().error);
        self.lost.clone().or(self.missed.clone()).or(active)
    }

    /// 通知和模块列表显示的内容。
    pub fn view(&self) -> View {
        let (snapshot, settings) = (self.snapshot(), &self.config.settings);
        let model = match &snapshot {
            Some(s) if settings.model.is_empty() => s.model.clone(),
            _ => settings.model.clone(),
        };
        View {
            enabled: self.config.notice && self.running(),
            server: self.config.server.is_some(),
            holding: self.pair.is_some(),
            converting: self.converting,
            since: self.since,
            snapshot,
            error: self.audio_error(),
            model,
            pitch: settings.params.pitch,
        }
    }

    /// 告知通知线程。
    fn changed(&self) {
        if let Some(events) = &self.events {
            let _ = events.send(Event::Changed);
        }
    }

    /// 在通知中修改设置。
    pub fn edit(&mut self, change: impl FnOnce(&mut Settings)) -> Result<(), String> {
        let mut config = self.config.clone();
        change(&mut config.settings);
        self.edits += 1;
        self.set_config(config)
    }

    fn status(&mut self) -> Value {
        json!({
            // 应用已切换到虚拟麦克风。
            "holding": self.pair.is_some(),
            "converting": self.converting,
            "snapshot": self.snapshot(),
            "audio_error": self.audio_error(),
            "edits": self.edits,
            "notice_error": self.notice_error,
            "levels": lock(&self.source).as_ref().map(|c| c.levels()).unwrap_or_default(),
        })
    }

    /// 更换服务器，应用保持静音。
    fn set_server(&mut self, server: Server) -> Result<(), String> {
        self.stop();
        self.config.server = Some(server);
        self.changed();
        save("config.json", &self.config)
    }

    fn set_config(&mut self, config: Config) -> Result<(), String> {
        let old = std::mem::replace(&mut self.config, config);
        if old == self.config {
            return Ok(());
        }
        self.changed();
        save("config.json", &self.config)?;
        if self.config.silent && !old.silent {
            control::close_log();
        }
        if old.settings != self.config.settings {
            if let Some(client) = &*lock(&self.source) {
                client.set(self.config.settings.clone());
            }
        }
        let Some(pair) = &self.pair else {
            return Ok(());
        };
        if old.recorder != self.config.recorder {
            pair.active.listen(self.recorder());
        }
        if self.config.apps.is_empty() {
            self.release();
        } else if self.outdated() {
            self.hold()?;
        } else {
            self.missed = None;
        }
        Ok(())
    }

    /// 变声时使用的录音方式，未变声时为 None。
    fn recorder(&self) -> Option<Recorder> {
        self.converting.then_some(self.config.recorder)
    }

    pub fn start(&mut self) -> Result<(), String> {
        if self.closing {
            return Err("后台程序正在退出，请重试".into());
        }
        let server = self.config.server.clone().ok_or("请先连接服务器")?;
        if self.config.apps.is_empty() {
            return Err("请选择应用".into());
        }
        *lock(&self.source) = None;
        (self.converting, self.fatal) = (false, None);
        // 先切换到虚拟麦克风，再连接服务器。
        if self.pair.is_none() || self.lost.is_some() || self.outdated() {
            self.hold()?;
        }
        let client = Client::start(server, self.config.settings.clone(), "android")
            .map_err(|e| e.to_string())?;
        *lock(&self.source) = Some(Arc::new(client));
        self.converting = true;
        self.since = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |time| time.as_millis() as u64);
        self.pair.as_ref().unwrap().active.listen(self.recorder());
        self.remember();
        Ok(())
    }

    pub fn stop(&mut self) {
        self.converting = false;
        self.fatal = None;
        if let Some(pair) = &self.pair {
            pair.active.listen(None);
        }
        *lock(&self.source) = None;
        self.remember();
    }

    /// 应用恢复真实麦克风。
    pub fn quit(&mut self) {
        self.stop();
        self.release();
    }

    /// 清除登录信息、设置和日志，应用恢复真实麦克风。
    fn reset(&mut self) -> Result<(), String> {
        if self.converting {
            return Err("变声中不可清除数据".into());
        }
        self.stop();
        self.release();
        self.config = Config::default();
        match std::fs::remove_file(data_dir().join("config.json")) {
            Err(e) if e.kind() != ErrorKind::NotFound => {
                return Err(format!("无法清除数据：{e}"));
            }
            _ => {}
        }
        control::clear_log().map_err(|e| format!("无法清空日志：{e}"))
    }

    /// 所选应用与已切换的不同，或应用重新安装过。
    fn outdated(&self) -> bool {
        let same = |p: &Pair| p.apps == self.config.apps && !p.active.state().outdated;
        self.pair.as_ref().is_some_and(|p| !same(p))
    }

    /// 先启动新进程再结束旧进程，中间不会恢复真实麦克风。
    fn hold(&mut self) -> Result<(), String> {
        let apps = self.config.apps.clone();
        control::log(format!("microphone for {}", apps.join(", ")));
        let active = Bridge::spawn(&apps, &self.source).inspect_err(|e| {
            self.retry = Some(Instant::now() + RETRY);
            if self.pair.is_some() {
                self.missed = Some(format!("部分应用未替换麦克风，重试中（{e}）"));
                self.changed();
            }
        })?;
        let standby = Bridge::spawn(&apps, &self.source)
            .map_err(|e| control::log(format!("standby: {e}")))
            .ok();
        active.listen(self.recorder());
        if let Some(old) = self.pair.replace(Pair {
            apps,
            active,
            standby,
        }) {
            old.standby.into_iter().for_each(Bridge::quit);
            old.active.quit();
        }
        self.recovered();
        self.remember();
        Ok(())
    }

    /// 替换已生效，或已恢复真实麦克风。
    fn recovered(&mut self) {
        self.missed = None;
        self.orphans.drain(..).for_each(kill);
        if self.lost.take().is_some() {
            let _ = java(0, &["mute", "off"]).status();
        }
    }

    fn release(&mut self) {
        if let Some(pair) = self.pair.take() {
            control::log("real microphone");
            pair.standby.into_iter().for_each(Bridge::quit);
            pair.active.quit();
        }
        self.recovered();
        self.converting = false;
        self.remember();
    }

    /// 定时检查，替换意外退出的进程。
    fn check(&mut self) {
        let snapshot = lock(&self.source).as_ref().map(|c| c.snapshot());
        let now = snapshot.as_ref().map_or("stopped".into(), |s| {
            format!(
                "connected {}, engine {}, {}",
                s.connected, s.engine, s.message
            )
        });
        if now != self.logged {
            control::log(&now);
            self.logged = now;
            self.changed();
        }
        let ended = snapshot.filter(|s| s.fatal.is_some());
        if ended.is_some() {
            self.stop();
            self.fatal = ended;
        }
        let recorder = self.recorder();
        let Some(pair) = &mut self.pair else { return };
        if !pair.active.alive() {
            control::log("active bridge died");
            match pair.standby.take().and_then(|mut b| b.alive().then_some(b)) {
                Some(standby) => {
                    pair.active = standby;
                    pair.active.listen(recorder);
                }
                None => match Bridge::spawn(&pair.apps, &self.source) {
                    Ok(fresh) => {
                        fresh.listen(recorder);
                        pair.active = fresh;
                        self.recovered();
                    }
                    Err(e) => {
                        if self.lost.is_none() {
                            // 已无法替换麦克风，尝试关闭系统麦克风。
                            let _ = java(0, &["mute", "on"]).status();
                        }
                        self.lost = Some(format!(
                            "麦克风替换失效，已尝试关闭系统麦克风（{e}）。点击“退出”可恢复"
                        ));
                        self.changed();
                        return;
                    }
                },
            }
            self.remember();
            return;
        }
        if !pair.standby.as_mut().is_some_and(Bridge::alive) {
            pair.standby = Bridge::spawn(&pair.apps, &self.source)
                .map_err(|e| control::log(format!("standby: {e}")))
                .ok();
            self.remember();
        }
        if self.outdated() && self.retry.is_none_or(|at| Instant::now() >= at) {
            let _ = self.hold();
        }
    }

    fn remember(&self) {
        self.changed();
        let bridges = self
            .pair
            .iter()
            .flat_map(|p| p.standby.iter().chain([&p.active]))
            .map(Bridge::id)
            .chain(self.orphans.iter().copied())
            .collect();
        let _ = save(
            "session.json",
            &Session {
                boot: boot_id(),
                converting: self.converting,
                bridges,
            },
        );
    }

    /// worker 崩溃后接管仍在输出静音的旧进程。
    fn resume(&mut self) {
        let Some(old) = load::<Session>("session.json") else {
            return;
        };
        if old.bridges.is_empty() || old.boot != boot_id() {
            return;
        }
        control::log("taking over from a crashed worker");
        let result = if old.converting {
            self.start()
        } else {
            self.hold()
        };
        self.orphans = old.bridges;
        match result {
            Ok(()) => self.recovered(),
            // 保留旧进程，继续输出静音。
            Err(e) => self.lost = Some(e),
        }
    }
}

fn kill(id: u32) {
    #[cfg(unix)]
    {
        let name = std::fs::read_to_string(format!("/proc/{id}/cmdline")).unwrap_or_default();
        if name.starts_with("cloud-rvc-bridge") {
            let _ = std::process::Command::new("kill")
                .args(["-9", &id.to_string()])
                .status();
        }
    }
    #[cfg(windows)]
    let _ = std::process::Command::new("taskkill")
        .args(["/F", "/T", "/PID", &id.to_string()])
        .output();
}
