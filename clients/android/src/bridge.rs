//! 管理提供虚拟麦克风的 Java 进程（Bridge.java）。

use std::io::{BufReader, Read, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

use cloud_rvc_core::{Client, FRAME, RATE};
use serde::{Deserialize, Serialize};
use sonora::config::{AdaptiveDigital, GainController2};
use sonora::{AudioProcessing, StreamConfig};

use crate::{control, module_dir};

const SHELL_UID: u32 = 2000;

pub type Source = Arc<Mutex<Option<Arc<Client>>>>;

#[derive(Clone, Default)]
pub struct State {
    /// 规则已生效，应用已改用虚拟麦克风。
    pub registered: bool,
    pub error: Option<String>,
    /// 正在使用；备用进程只输出静音。
    pub active: bool,
    /// 应用重新安装过，规则对它不再有效。
    pub outdated: bool,
    recorder: Recorder,
}

/// 录音方式，数值为 MediaRecorder.AudioSource。
#[derive(Clone, Copy, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Recorder {
    /// 通话，由系统消除扬声器的回声。
    Call = 7,
    /// 设置中无法识别的值也按普通录音处理。
    #[default]
    #[serde(other)]
    Mic = 1,
}

pub struct Bridge {
    child: Child,
    stdin: Arc<Mutex<ChildStdin>>,
    state: Arc<Mutex<State>>,
}

pub fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn java(uid: u32, args: &[&str]) -> Command {
    // 测试时替换为模拟程序。
    let mut command = match std::env::var("CLOUD_RVC_BRIDGE") {
        Ok(test) => {
            let _ = uid;
            let mut parts = test.split('|');
            let mut c = Command::new(parts.next().unwrap());
            c.args(parts);
            c
        }
        Err(_) => {
            let mut c = Command::new("/system/bin/app_process");
            #[allow(unused_mut)]
            let mut jar = module_dir().join("bridge.jar");
            #[cfg(unix)]
            if uid != 0 {
                // shell 用户无法读取模块目录，需要复制一份。
                use std::os::unix::{fs::PermissionsExt, process::CommandExt};
                let copy = std::path::PathBuf::from("/data/local/tmp/cloud-rvc-bridge.jar");
                let _ = std::fs::remove_file(&copy);
                let _ = std::fs::copy(&jar, &copy);
                let _ = std::fs::set_permissions(&copy, std::fs::Permissions::from_mode(0o444));
                jar = copy;
                c.uid(uid).gid(uid);
            }
            c.env("CLASSPATH", &jar);
            c.args([
                "/system/bin",
                if args[0] == "notice" {
                    "--nice-name=cloud-rvc-notice"
                } else {
                    "--nice-name=cloud-rvc-bridge"
                },
                "com.cloudrvc.Bridge",
            ]);
            c
        }
    };
    command.args(args);
    command.stderr(control::log_file().map_or(Stdio::null(), Stdio::from));
    command
}

impl Bridge {
    /// 启动并等待系统接受规则。
    pub fn spawn(apps: &[String], source: &Source) -> Result<Self, String> {
        let first = Self::spawn_as(SHELL_UID, apps, source);
        // 部分系统不允许 shell 用户使用，改用 root 再试。
        first.or_else(|e| {
            Self::spawn_as(0, apps, source)
                .map_err(|e2| if e == e2 { e } else { format!("{e}；{e2}") })
        })
    }

    fn spawn_as(uid: u32, apps: &[String], source: &Source) -> Result<Self, String> {
        let mut command = java(uid, &["run", &uid.to_string(), &apps.join(",")]);
        // 独立进程组，本进程崩溃时不受影响。
        #[cfg(unix)]
        std::os::unix::process::CommandExt::process_group(&mut command, 0);
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|e| format!("无法启动麦克风程序：{e}"))?;
        let stdin = Arc::new(Mutex::new(child.stdin.take().unwrap()));
        let stdout = child.stdout.take().unwrap();
        let state = Arc::new(Mutex::new(State::default()));
        let (input, shared, source) = (stdin.clone(), state.clone(), source.clone());
        let id = child.id();
        std::thread::spawn(move || {
            let ended = relay(id, stdout, &input, &shared, &source);
            control::log(format!("bridge {id}: {ended:?}"));
        });
        let mut bridge = Self {
            child,
            stdin,
            state,
        };
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if bridge.state().registered {
                return Ok(bridge);
            }
            if !bridge.alive() || Instant::now() > deadline {
                std::thread::sleep(Duration::from_millis(50));
                let reason = bridge
                    .state()
                    .error
                    .unwrap_or_else(|| "麦克风程序没有响应".into());
                bridge.kill();
                return Err(reason);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    pub fn id(&self) -> u32 {
        self.child.id()
    }

    pub fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    pub fn state(&self) -> State {
        lock(&self.state).clone()
    }

    /// 启用，并打开真实麦克风；None 为关闭。
    pub fn listen(&self, recorder: Option<Recorder>) {
        let mut state = lock(&self.state);
        (state.active, state.recorder) = (true, recorder.unwrap_or_default());
        drop(state);
        let _ = match recorder {
            Some(recorder) => lock(&self.stdin).write_all(&[b'A', recorder as u8]),
            None => lock(&self.stdin).write_all(b"I"),
        };
    }

    /// 退出；没有其他进程时，应用恢复真实麦克风。
    pub fn quit(mut self) {
        let _ = lock(&self.stdin).write_all(b"Q");
        for _ in 0..50 {
            if !self.alive() {
                return;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        self.kill();
    }

    fn kill(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// 自动增益。通话录音的音量比普通录音低，部分手机相差 20 dB 以上。
fn leveler() -> AudioProcessing {
    let stream = StreamConfig::new(RATE as u32, 1);
    AudioProcessing::builder()
        .config(sonora::Config {
            gain_controller2: Some(GainController2 {
                adaptive_digital: Some(AdaptiveDigital::default()),
                ..Default::default()
            }),
            ..Default::default()
        })
        .capture_config(stream)
        .render_config(stream)
        .build()
}

fn relay(
    id: u32,
    stdout: impl Read,
    stdin: &Mutex<ChildStdin>,
    state: &Mutex<State>,
    source: &Source,
) -> std::io::Result<()> {
    let mut stdout = BufReader::with_capacity(4096, stdout);
    let (mut bytes, mut pcm) = ([0u8; FRAME * 2], [0i16; FRAME]);
    let mut level = None;
    loop {
        let mut kind = [0u8];
        stdout.read_exact(&mut kind)?;
        match kind[0] {
            b'M' => {
                stdout.read_exact(&mut bytes)?;
                for (sample, b) in pcm.iter_mut().zip(bytes.as_chunks().0) {
                    *sample = i16::from_le_bytes(*b);
                }
                if lock(state).recorder == Recorder::Call {
                    let level = level.get_or_insert_with(leveler);
                    let quiet = pcm;
                    // 每次处理 10 ms
                    for (from, to) in quiet.chunks(FRAME / 2).zip(pcm.chunks_mut(FRAME / 2)) {
                        let _ = level.process_capture_i16(from, to);
                    }
                } else {
                    level = None;
                }
                if let Some(client) = &*lock(source) {
                    client.capture(&pcm);
                }
            }
            b'P' => {
                // 只发送变声结果或静音。
                let active = lock(state).active;
                match &*lock(source) {
                    Some(client) if active => client.play(&mut pcm),
                    _ => pcm.fill(0),
                }
                let mut message = Vec::with_capacity(1 + FRAME * 2);
                message.push(b'F');
                message.extend(pcm.iter().flat_map(|s| s.to_le_bytes()));
                lock(stdin).write_all(&message)?;
            }
            b'U' => lock(state).outdated = true,
            b'S' | b'E' => {
                let mut length = [0u8; 2];
                stdout.read_exact(&mut length)?;
                let mut text = vec![0; u16::from_be_bytes(length) as usize];
                stdout.read_exact(&mut text)?;
                let text = String::from_utf8_lossy(&text).into_owned();
                control::log(format!("bridge {id}: {text}"));
                let mut state = lock(state);
                if kind[0] == b'E' {
                    state.error = Some(text);
                } else {
                    state.registered = true;
                    state.error = None;
                }
            }
            _ => return Err(std::io::Error::other("unknown message from the bridge")),
        }
    }
}
