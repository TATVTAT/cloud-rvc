//! WebUI 与 worker 之间的通信，每行一个 JSON。

use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::process::{Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use base64::Engine;
use serde_json::{json, Value};

use crate::data_dir;

/// 手机上用 Unix 套接字；Windows 仅用于测试，改用本机端口。
#[cfg(unix)]
mod socket {
    pub use std::os::unix::net::{UnixListener as Listener, UnixStream as Stream};

    fn path() -> std::path::PathBuf {
        crate::data_dir().join("control.sock")
    }
    pub fn connect() -> std::io::Result<Stream> {
        Stream::connect(path())
    }
    pub fn listen() -> std::io::Result<Listener> {
        let _ = std::fs::remove_file(path());
        Listener::bind(path())
    }
}
#[cfg(windows)]
mod socket {
    pub use std::net::{TcpListener as Listener, TcpStream as Stream};

    fn path() -> std::path::PathBuf {
        crate::data_dir().join("control.port")
    }
    pub fn connect() -> std::io::Result<Stream> {
        let port: u16 = std::fs::read_to_string(path())?
            .parse()
            .map_err(std::io::Error::other)?;
        Stream::connect_timeout(
            &([127, 0, 0, 1], port).into(),
            std::time::Duration::from_secs(1),
        )
    }
    pub fn listen() -> std::io::Result<Listener> {
        let listener = Listener::bind("127.0.0.1:0")?;
        std::fs::write(path(), listener.local_addr()?.port().to_string())?;
        Ok(listener)
    }
}

pub fn ctl(request: &str) {
    let answer = base64::engine::general_purpose::STANDARD
        .decode(request)
        .map_err(|e| e.to_string())
        .and_then(|request| ask(&request))
        .unwrap_or_else(|e| json!({ "error": e }).to_string());
    println!("{}", answer.trim_end());
}

pub fn watch() {
    match send(br#"{"cmd":"watch"}"#, 20) {
        Ok(stream) => BufReader::new(stream)
            .lines()
            .map_while(Result::ok)
            .for_each(|line| println!("{line}")),
        Err(e) => {
            eprintln!("{e}");
            std::process::exit(1);
        }
    }
}

fn ask(request: &[u8]) -> Result<String, String> {
    let mut answer = String::new();
    // 启动服务最多需要一分多钟，其他请求在 30 秒内完成。
    let slow = serde_json::from_slice::<Value>(request).is_ok_and(|r| r["cmd"] == "service");
    BufReader::new(send(request, if slow { 120 } else { 40 })?)
        .read_line(&mut answer)
        .map_err(|e| format!("后台程序没有响应：{e}"))?;
    if answer.is_empty() {
        Err("后台程序已重启，请重试".into())
    } else {
        Ok(answer)
    }
}

/// 发送请求，后台程序未运行时先启动。`wait` 是等待应答的秒数。
fn send(request: &[u8], wait: u64) -> Result<socket::Stream, String> {
    let mut stream = match socket::connect() {
        Ok(stream) => stream,
        Err(_) => {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut started = false;
            loop {
                // 锁被占用说明后台程序正在重启 worker 或即将退出。
                if !started && data_lock().map_err(|e| e.to_string())?.is_some() {
                    start_daemon().map_err(|e| format!("无法启动后台程序：{e}"))?;
                    started = true;
                }
                sleep(Duration::from_millis(50));
                match socket::connect() {
                    Ok(stream) => break stream,
                    Err(e) if Instant::now() > deadline => {
                        return Err(format!("后台程序没有响应：{e}"))
                    }
                    Err(_) => {}
                }
            }
        }
    };
    stream
        .set_read_timeout(Some(Duration::from_secs(wait)))
        .and_then(|_| stream.write_all(request))
        .and_then(|_| stream.write_all(b"\n"))
        .map_err(|e| format!("后台程序没有响应：{e}"))?;
    Ok(stream)
}

pub fn log(text: impl std::fmt::Display) {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    eprintln!(
        "{:02}:{:02}:{:02}Z {text}",
        now / 3600 % 24,
        now / 60 % 60,
        now % 60
    );
}

pub fn log_file() -> std::io::Result<File> {
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(data_dir().join("log.txt"))
}

/// 后台程序的单实例锁，None 表示已被占用。
fn data_lock() -> std::io::Result<Option<File>> {
    std::fs::create_dir_all(data_dir())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(data_dir(), std::fs::Permissions::from_mode(0o700))?;
    }
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(data_dir().join("lock"))?;
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(std::fs::TryLockError::WouldBlock) => Ok(None),
        Err(std::fs::TryLockError::Error(e)) => Err(e),
    }
}

fn start_daemon() -> std::io::Result<()> {
    // 每次启动新建日志，保留上一份。
    let log = data_dir().join("log.txt");
    let _ = std::fs::rename(&log, data_dir().join("log.old.txt"));
    let mut command = Command::new(std::env::current_exe()?);
    command
        .arg("daemon")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(log_file()?);
    detach(&mut command);
    command.spawn().map(|_| ())
}

/// 脱离启动它的 shell。
fn detach(command: &mut Command) {
    #[cfg(unix)]
    std::os::unix::process::CommandExt::process_group(command, 0);
    #[cfg(windows)]
    std::os::windows::process::CommandExt::creation_flags(command, 0x0000_0008);
    // DETACHED_PROCESS
}

/// worker 崩溃后自动重启，期间虚拟麦克风保持静音。
pub fn daemon() {
    let Ok(Some(_lock)) = data_lock() else { return };
    leave_app();
    loop {
        let worker =
            std::env::current_exe().and_then(|exe| Command::new(exe).arg("worker").status());
        match worker {
            Ok(status) if status.success() => return,
            other => log(format!("worker stopped: {other:?}")),
        }
        sleep(Duration::from_millis(300));
    }
}

/// 离开 root 管理器的进程组，避免随管理器被冻结或结束。
fn leave_app() {
    #[cfg(target_os = "android")]
    {
        let id = std::process::id().to_string();
        for group in ["/acct", "/dev/cg2_bpf", "/sys/fs/cgroup"] {
            let _ = std::fs::write(format!("{group}/cgroup.procs"), &id);
        }
        let _ = std::fs::write("/proc/self/oom_score_adj", "-1000");
    }
}

/// 发送一行，对方已断开时返回 false。
pub type Send<'a> = &'a mut dyn FnMut(&Value) -> bool;

/// 处理请求，每个连接一个线程；`handle` 返回 true 时退出进程。
pub fn serve(
    handle: impl Fn(Value, Send) -> bool + std::marker::Send + Sync + 'static,
) -> std::io::Result<()> {
    let handle = std::sync::Arc::new(handle);
    for stream in socket::listen()?.incoming() {
        let Ok(mut stream) = stream else { continue };
        let handle = handle.clone();
        std::thread::spawn(move || {
            let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
            let mut line = String::new();
            if BufReader::new((&stream).take(1 << 20))
                .read_line(&mut line)
                .is_err()
            {
                return;
            }
            let mut send = |answer: &Value| writeln!(stream, "{answer}").is_ok();
            let stop = match serde_json::from_str(&line) {
                Ok(request) => handle(request, &mut send),
                Err(e) => {
                    send(&json!({ "error": e.to_string() }));
                    false
                }
            };
            if stop {
                std::process::exit(0);
            }
        });
    }
    Ok(())
}
