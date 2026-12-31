//! 常驻通知，以及 root 管理器模块列表中的状态。

use std::io::{BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, Stdio};
use std::sync::mpsc::{Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use cloud_rvc_core::{english, tr, Server, Snapshot};
use serde_json::{json, Value};

use crate::bridge::{java, lock};
use crate::worker::{with_server, Worker};
use crate::{control, module_dir};

/// 子菜单无操作时返回。
const MENU: Duration = Duration::from_secs(20);
const MESSAGE: Duration = Duration::from_secs(6);
/// 仅延迟变化时的更新间隔。
const REFRESH: Duration = Duration::from_secs(3);
/// 连续切换模型时，停下后才加载。
const SETTLE: Duration = Duration::from_millis(800);
const RETRY: Duration = Duration::from_secs(30);
const PITCH: f32 = 16.0;
/// 与 module.prop 中的说明相同。
const ABOUT: &str = "RVC 实时变声麦克风，需连接 cloud-rvc 服务端";

pub enum Event {
    /// 状态或设置有变化。
    Changed,
    /// 通知已显示。
    Ready,
    Clicked(String),
    Models(Result<Vec<String>, String>),
    Failed(String),
    /// 通知进程已退出，附进程号。
    Ended(u32),
}

/// 显示所需的状态。
#[derive(Clone, Default)]
pub struct View {
    /// 打开了常驻通知，并且正在运行。
    pub enabled: bool,
    pub server: bool,
    pub holding: bool,
    pub converting: bool,
    /// 开始变声的时间，Unix 毫秒。
    pub since: u64,
    pub snapshot: Option<Snapshot>,
    pub error: Option<String>,
    pub model: String,
    pub pitch: f32,
}

/// 标题和说明，与界面顶部的状态一致。
fn words(view: &View) -> (&'static str, String) {
    if let Some(error) = &view.error {
        return ("麦克风异常", error.clone());
    }
    let muted = || "已静音".to_string();
    match &view.snapshot {
        Some(s) if view.converting && !s.connected && s.message == "正在连接" => {
            ("连接中", muted())
        }
        Some(s) if view.converting && !s.connected => ("重连中", format!("已静音，{}", s.message)),
        Some(s) if view.converting => match s.engine.as_str() {
            "failed" => ("变声异常，已静音", s.engine_error.clone()),
            "idle" => ("请选择 .pth文件", muted()),
            "ready" if !s.notice.is_empty() => ("正在变声", s.notice.clone()),
            "ready" if s.slow => ("正在变声", "推理较慢，请增大采样长度".into()),
            "ready" => {
                let mut parts = vec![short(&view.model).to_string()];
                parts.extend(delay(view));
                if view.pitch != 0.0 {
                    parts.push(tr(&format!("音调 {:+}", view.pitch)));
                }
                ("正在变声", parts.join(" · "))
            }
            _ if english() => ("Loading model", muted()),
            _ => ("加载模型", muted()),
        },
        Some(s) if s.fatal.is_some() => (
            if view.holding {
                "已停止，已静音"
            } else {
                "已停止"
            },
            s.fatal.clone().unwrap(),
        ),
        _ if view.holding => ("已停止", "麦克风：静音".into()),
        // 以下只用于模块列表。
        _ if !view.server => ("未连接", String::new()),
        _ => ("未开始", String::new()),
    }
}

/// 加上 20 ms 的声卡缓冲，与界面相同；取整以减少更新。
fn delay(view: &View) -> Option<String> {
    let ms = view.snapshot.as_ref()?.delay_ms? + 20;
    Some(format!("{} ms", (ms + 5) / 10 * 10))
}

/// 去掉文件夹和扩展名。
fn short(model: &str) -> &str {
    let name = model.rsplit('/').next().unwrap_or(model);
    plain(name)
}

fn plain(model: &str) -> &str {
    let end = model.len().saturating_sub(4);
    match model.get(end..) {
        Some(tail) if tail.eq_ignore_ascii_case(".pth") => &model[..end],
        _ => model,
    }
}

/// 模块列表中显示的状态。
fn summary(view: &View) -> String {
    let (title, _) = words(view);
    if title == "正在变声" {
        format!("{title}：{}", short(&view.model))
    } else if view.holding && !title.contains("静音") && view.error.is_none() {
        format!("{title}，已静音")
    } else {
        title.into()
    }
}

/// 把状态写入 module.prop 的说明，管理器刷新列表时读取。
pub fn describe(view: &View) {
    let (path, temp) = (
        module_dir().join("module.prop"),
        module_dir().join("module.prop.tmp"),
    );
    let Ok(old) = std::fs::read_to_string(&path) else {
        return;
    };
    let (state, about) = (tr(&summary(view)), tr(ABOUT));
    let new: String = old
        .lines()
        .map(|line| match line.starts_with("description=") {
            true => format!("description=[{state}] {about}\n"),
            false => format!("{line}\n"),
        })
        .collect();
    if new != old {
        // 直接替换，管理器不会读到写了一半的文件。
        let written = std::fs::write(&temp, new).and_then(|_| std::fs::rename(&temp, &path));
        if let Err(e) = written {
            control::log(format!("module.prop: {e}"));
        }
    }
}

#[derive(Clone, Copy, Default, PartialEq)]
enum Menu {
    #[default]
    Main,
    Model,
    Pitch,
    Quit,
}

/// 显示通知的 Java 进程（Notice.java）。
struct Process {
    child: Child,
    stdin: ChildStdin,
}

impl Process {
    fn spawn(events: &Sender<Event>) -> Result<Self, String> {
        let mut command = java(0, &["notice"]);
        #[cfg(unix)]
        std::os::unix::process::CommandExt::process_group(&mut command, 0);
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|e| e.to_string())?;
        let (stdin, stdout) = (child.stdin.take().unwrap(), child.stdout.take().unwrap());
        let (id, events) = (child.id(), events.clone());
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                let _ = events.send(match line.strip_prefix("error ") {
                    Some(error) => Event::Failed(error.into()),
                    None if line == "ready" => Event::Ready,
                    None => Event::Clicked(line),
                });
            }
            let _ = events.send(Event::Ended(id));
        });
        Ok(Self { child, stdin })
    }

    /// 输入结束后，进程移除通知并退出。
    fn close(self) {
        let Self { mut child, stdin } = self;
        drop(stdin);
        std::thread::spawn(move || {
            for _ in 0..100 {
                if !matches!(child.try_wait(), Ok(None)) {
                    return;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            let _ = child.kill();
            let _ = child.wait();
        });
    }
}

struct Panel {
    worker: Arc<Mutex<Worker>>,
    events: Sender<Event>,
    process: Option<Process>,
    /// 启动失败后，到时间再试。
    retry: Option<Instant>,
    menu: Menu,
    used: Instant,
    message: Option<(String, Instant)>,
    models: Option<Vec<String>>,
    /// 已选择、尚未加载的模型。
    picked: Option<(String, Instant)>,
    /// 上次发送的内容，前者不含延迟。
    sent: (Value, Value),
    sent_at: Instant,
    described: String,
}

pub fn run(worker: Arc<Mutex<Worker>>, events: Sender<Event>, inbox: Receiver<Event>) {
    let now = Instant::now();
    let mut panel = Panel {
        worker,
        events,
        process: None,
        retry: None,
        menu: Menu::Main,
        used: now,
        message: None,
        models: None,
        picked: None,
        sent: Default::default(),
        sent_at: now,
        described: String::new(),
    };
    let mut again = false;
    loop {
        let wait = panel.update(again);
        let first = inbox.recv_timeout(wait).ok();
        // 点击过的按钮需要重新发送才能再次使用。
        again = false;
        for event in first
            .into_iter()
            .chain(inbox.try_iter().collect::<Vec<_>>())
        {
            again |= panel.handle(event);
        }
    }
}

impl Panel {
    /// 刷新两处显示，返回下次刷新前等待的时间。
    fn update(&mut self, again: bool) -> Duration {
        let now = Instant::now();
        let view = lock(&self.worker).view();
        let state = summary(&view);
        if state != self.described {
            describe(&view);
            self.described = state;
        }
        if !view.enabled {
            if let Some(process) = self.process.take() {
                process.close();
            }
            (self.retry, self.menu, self.message, self.picked) = (None, Menu::Main, None, None);
            return Duration::from_secs(3600);
        }
        if self.menu != Menu::Main && now >= self.used + MENU {
            self.menu = Menu::Main;
        }
        self.message.take_if(|(_, end)| now >= *end);
        if let Some((model, _)) = self.picked.take_if(|(_, at)| now >= *at) {
            self.choose(model);
            return Duration::ZERO;
        }
        if self.process.is_none() && self.retry.is_none_or(|at| now >= at) {
            self.retry = Some(now + RETRY);
            self.sent = Default::default();
            match Process::spawn(&self.events) {
                Ok(process) => self.process = Some(process),
                Err(e) => self.fail(&e),
            }
        }
        let steady = self.card(&View {
            snapshot: view.snapshot.clone().map(|s| Snapshot {
                delay_ms: None,
                ..s
            }),
            ..view.clone()
        });
        let card = self.card(&view);
        let due = steady != self.sent.0 || card != self.sent.1 && now >= self.sent_at + REFRESH;
        if let Some(process) = self.process.as_mut().filter(|_| again || due) {
            // 进程已退出时，由 Event::Ended 处理。
            let _ = writeln!(process.stdin, "{card}");
            (self.sent, self.sent_at) = ((steady, card), now);
        }
        [
            view.converting.then_some(now + Duration::from_secs(1)),
            (self.menu != Menu::Main).then_some(self.used + MENU),
            self.message.as_ref().map(|(_, end)| *end),
            self.picked.as_ref().map(|(_, at)| *at),
            self.retry.filter(|_| self.process.is_none()),
        ]
        .into_iter()
        .flatten()
        .min()
        .map_or(Duration::from_secs(3600), |at| {
            at.saturating_duration_since(now)
        })
    }

    fn card(&self, view: &View) -> Value {
        let (mut title, mut text) = words(view);
        let state = title;
        let mut heading = String::new();
        let mut buttons: Vec<(&str, &str)> = Vec::new();
        let mut main = "";
        match self.menu {
            Menu::Main => {
                buttons.extend(if view.converting {
                    [("stop", "停止"), ("model", "模型"), ("pitch", "音调")]
                } else {
                    [("start", "开始"), ("model", "模型"), ("quit", "退出")]
                });
            }
            Menu::Model => {
                title = "加载模型";
                let name = self.picked.as_ref().map_or(&view.model, |(name, _)| name);
                text = match &self.models {
                    None => "正在读取".into(),
                    Some(list) if list.is_empty() => "暂无模型".into(),
                    Some(list) => {
                        if list.len() > 1 || list[0] != *name {
                            buttons.extend([("previous", "上个"), ("next", "下个")]);
                            main = "next";
                        }
                        let loading = self.picked.is_some()
                            || view.converting
                                && view
                                    .snapshot
                                    .as_ref()
                                    .is_some_and(|s| s.engine == "loading");
                        heading = short(name).into();
                        place(list, name, if loading { "加载中" } else { state })
                    }
                };
                buttons.push(("done", "完成"));
            }
            Menu::Pitch => {
                heading = format!("{} {:+}", tr("音调设置"), view.pitch).replace("+0", "0");
                text = state.into();
                buttons.extend([("lower", "−1"), ("higher", "+1"), ("done", "完成")]);
                main = "higher";
            }
            Menu::Quit => {
                title = "恢复真实麦克风？";
                text = "所选应用将收到原声".into();
                buttons.extend([("restore", "恢复"), ("done", "取消")]);
            }
        }
        if let Some((message, _)) = &self.message {
            text.clone_from(message);
        }
        let live = view.converting && state == "正在变声";
        let buttons: Vec<_> = buttons.iter().map(|(id, name)| (id, tr(name))).collect();
        json!({
            "title": if heading.is_empty() { tr(title) } else { heading },
            "text": tr(&text),
            "since": if live { view.since } else { 0 },
            "brief": delay(view).filter(|_| live).unwrap_or_default(),
            "buttons": buttons,
            "main": main,
        })
    }

    /// 返回是否需要重新发送。
    fn handle(&mut self, event: Event) -> bool {
        match event {
            Event::Changed => {}
            Event::Ready => lock(&self.worker).notice_error = None,
            Event::Clicked(button) => {
                self.click(&button);
                return true;
            }
            Event::Models(found) => match found {
                Ok(models) => self.models = Some(models),
                Err(e) => {
                    self.menu = Menu::Main;
                    self.say(e);
                }
            },
            Event::Failed(error) => self.fail(&error),
            Event::Ended(id) => {
                if self.process.as_ref().is_some_and(|p| p.child.id() == id) {
                    control::log("notice process ended");
                    if let Some(process) = self.process.take() {
                        process.close();
                    }
                }
            }
        }
        false
    }

    fn fail(&self, error: &str) {
        control::log(format!("notice: {error}"));
        lock(&self.worker).notice_error = Some(format!("通知无法显示：{error}"));
    }

    fn say(&mut self, message: String) {
        self.message = Some((message, Instant::now() + MESSAGE));
    }

    fn click(&mut self, button: &str) {
        (self.used, self.message) = (Instant::now(), None);
        let view = lock(&self.worker).view();
        match button {
            "start" if !view.converting => self.start(&view),
            "stop" => lock(&self.worker).stop(),
            "model" => {
                (self.menu, self.models) = (Menu::Model, None);
                let (worker, events) = (self.worker.clone(), self.events.clone());
                std::thread::spawn(move || {
                    let found = with_server(&worker, Server::state);
                    let _ = events.send(Event::Models(
                        found.map(|s| models(&s)).map_err(|e| e.message),
                    ));
                });
            }
            "previous" | "next" if self.menu == Menu::Model => {
                let list = self.models.as_deref().unwrap_or_default();
                let name = self.picked.as_ref().map_or(&view.model, |(name, _)| name);
                let step = if button == "next" { 1 } else { list.len() - 1 };
                let next = match list.iter().position(|m| m == name) {
                    Some(at) => list.get((at + step) % list.len()),
                    None => list.first(),
                };
                self.picked = next.map(|name| (name.clone(), self.used + SETTLE));
            }
            "pitch" => self.menu = Menu::Pitch,
            "lower" | "higher" => {
                let step = if button == "lower" { -1.0 } else { 1.0 };
                let pitch = (view.pitch + step).clamp(-PITCH, PITCH);
                self.edit(|settings| settings.params.pitch = pitch);
            }
            "lost" => self.say("无法打开模块页面".into()),
            "quit" => self.menu = Menu::Quit,
            "restore" if self.menu == Menu::Quit => {
                self.menu = Menu::Main;
                lock(&self.worker).quit();
            }
            "done" => {
                if let Some((model, _)) = self.picked.take() {
                    self.choose(model);
                }
                self.menu = Menu::Main;
            }
            _ => {}
        }
    }

    fn start(&mut self, view: &View) {
        if view.model.is_empty() {
            return self.say("请选择 .pth文件".into());
        }
        let started = lock(&self.worker).start();
        if let Err(e) = started {
            self.say(e);
        }
    }

    fn choose(&mut self, model: String) {
        self.edit(|settings| (settings.model, settings.index) = (model, "auto".into()));
    }

    fn edit(&mut self, change: impl FnOnce(&mut cloud_rvc_core::Settings)) {
        let done = lock(&self.worker).edit(change);
        if let Err(e) = done {
            self.say(e);
        }
    }
}

/// 当前模型的序号，标题已显示名称。
fn place(list: &[String], name: &str, state: &str) -> String {
    let place = match list.iter().position(|m| m == name) {
        Some(at) => format!("{}/{}", at + 1, list.len()),
        None if name.is_empty() => "未选择".into(),
        None => format!("共 {} 个", list.len()),
    };
    match state {
        "加载中" | "连接中" | "重连中" => format!("{} · {}", tr(&place), tr(state)),
        _ => place,
    }
}

fn models(state: &Value) -> Vec<String> {
    let files = state["files"].as_array().into_iter().flatten();
    files
        .filter_map(|f| f["name"].as_str())
        .filter(|name| plain(name) != *name)
        .map(String::from)
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn converting(engine: &str) -> View {
        View {
            enabled: true,
            server: true,
            holding: true,
            converting: true,
            snapshot: Some(Snapshot {
                connected: true,
                engine: engine.into(),
                delay_ms: Some(246),
                ..Default::default()
            }),
            model: "集合/声音.PTH".into(),
            pitch: 4.0,
            ..Default::default()
        }
    }

    #[test]
    fn numbers_the_models() {
        let list = ["甲.pth", "集合/乙.pth"].map(String::from);
        assert_eq!(place(&list, "集合/乙.pth", "正在变声"), "2/2");
        assert_eq!(place(&list, "甲.pth", "加载中"), "1/2 · 加载中");
        assert_eq!(place(&list, "丙.pth", "重连中"), "共 2 个 · 重连中");
        assert_eq!(place(&list, "", "未开始"), "未选择");
    }

    #[test]
    fn tells_the_state() {
        let idle = View::default();
        assert_eq!(words(&idle), ("未连接", String::new()));
        assert_eq!(summary(&idle), "未连接");
        let live = converting("ready");
        assert_eq!(words(&live), ("正在变声", "声音 · 270 ms · 音调 +4".into()));
        assert_eq!(summary(&live), "正在变声：声音");
        assert_eq!(summary(&converting("loading")), "加载模型，已静音");
        let mut lost = converting("ready");
        let snapshot = lost.snapshot.as_mut().unwrap();
        (snapshot.connected, snapshot.message) = (false, "连接超时".into());
        assert_eq!(words(&lost), ("重连中", "已静音，连接超时".into()));
        let stopped = View {
            server: true,
            holding: true,
            ..Default::default()
        };
        assert_eq!(summary(&stopped), "已停止，已静音");
    }
}
