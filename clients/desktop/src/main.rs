#![windows_subsystem = "windows"]

mod audio;
mod config;

use std::io::ErrorKind;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use audio::{Audio, DeviceInfo};
use cloud_rvc_core::{
    tr, use_english, Client, Error, Login, Params, Server, Settings, Snapshot, Uploads,
};
use config::Config;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, State, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use windows::Win32::Globalization::GetUserDefaultUILanguage;

struct App {
    path: PathBuf,
    config: Mutex<Config>,
    running: Mutex<Option<Running>>,
    fatal: Mutex<Option<Snapshot>>,
    uploads: Uploads,
}

// 按顺序释放：先停音频设备，再断开连接。
struct Running {
    audio: Audio,
    client: Arc<Client>,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

impl App {
    /// 请求服务器，登录信息更新后保存。
    fn with_server<T>(
        &self,
        work: impl FnOnce(&mut Server) -> Result<T, Error>,
    ) -> Result<T, Error> {
        let saved = lock(&self.config).server.clone();
        let mut server = saved
            .clone()
            .ok_or_else(|| Error::relogin("请先连接服务器"))?;
        let result = work(&mut server);
        let mut config = lock(&self.config);
        // 期间可能已更换服务器。
        if config.server == saved && saved.as_ref() != Some(&server) {
            config.server = Some(server);
            config.save(&self.path)?;
        }
        result
    }
}

#[derive(Serialize)]
struct Devices {
    inputs: Vec<DeviceInfo>,
    outputs: Vec<DeviceInfo>,
}

/// 界面可修改的设置，不含登录信息。
#[derive(Deserialize)]
struct Choices {
    input: String,
    output: String,
    settings: Settings,
}

#[tauri::command]
fn get_config(app: State<App>) -> Value {
    let c = lock(&app.config);
    json!({
        "way": c.server.as_ref().map_or("password", Server::way),
        "address": c.server.as_ref().map(Server::address),
        "input": c.input,
        "output": c.output,
        "settings": c.settings,
        "defaults": Params::default(),
        "version": env!("CARGO_PKG_VERSION"),
    })
}

#[tauri::command(async)]
fn get_devices() -> Devices {
    Devices {
        inputs: audio::devices(true),
        outputs: audio::devices(false),
    }
}

#[tauri::command(async)]
fn set_config(app: State<App>, config: Choices) -> Result<(), String> {
    let (old, new) = {
        let mut current = lock(&app.config);
        let old = current.clone();
        (current.input, current.output, current.settings) =
            (config.input, config.output, config.settings);
        (old, current.clone())
    };
    if old == new {
        return Ok(());
    }
    if let Some(running) = lock(&app.running).as_mut() {
        if old.settings != new.settings {
            running.client.set(new.settings.clone());
        }
        if (&old.input, &old.output) != (&new.input, &new.output) {
            running.audio = Audio::start(running.client.clone(), &new.input, &new.output)
                .map_err(|e| e.to_string())?;
        }
    }
    new.save(&app.path)
}

#[tauri::command(async)]
fn login(app: State<App>, form: Login) -> Result<(), Error> {
    let known = lock(&app.config).server.clone();
    let server = cloud_rvc_core::login(&form, known.as_ref())?;
    stop(app.clone());
    let mut config = lock(&app.config);
    config.server = Some(server);
    Ok(config.save(&app.path)?)
}

#[tauri::command(async)]
fn server_state(app: State<App>) -> Result<Value, Error> {
    app.with_server(Server::state)
}

#[tauri::command(async)]
fn delete_file(app: State<App>, name: String) -> Result<(), Error> {
    app.with_server(|server| server.delete(&name))
}

/// 启动、停止或重启服务。
#[tauri::command(async)]
fn service(app: State<App>, action: String) -> Result<(), Error> {
    app.with_server(|server| server.service(&action))
}

/// 清除登录信息和所有设置。
#[tauri::command(async)]
fn reset(app: State<App>) -> Result<(), String> {
    if lock(&app.running).is_some() {
        return Err("变声中不可清除数据".into());
    }
    app.uploads.cancel();
    *lock(&app.fatal) = None;
    let mut config = lock(&app.config);
    *config = Config::default();
    match std::fs::remove_file(&app.path) {
        Err(e) if e.kind() != ErrorKind::NotFound => Err(format!("无法清除数据：{e}")),
        _ => Ok(()),
    }
}

/// 取消选择文件时返回 false。
#[tauri::command(async)]
fn upload(app: State<App>, window: WebviewWindow) -> Result<bool, Error> {
    let server = app.with_server(|server| Ok(server.clone()))?;
    let files = rfd::FileDialog::new()
        .set_parent(&window)
        .add_filter("RVC (*.pth, *.index)", &["pth", "index"])
        .pick_files();
    let Some(files) = files else { return Ok(false) };
    app.uploads
        .start(server, files.into_iter().map(Into::into).collect())?;
    Ok(true)
}

#[tauri::command]
fn upload_cancel(app: State<App>) {
    app.uploads.cancel();
}

#[tauri::command(async)]
fn start(app: State<App>) -> Result<(), Error> {
    let server = app.with_server(|server| Ok(server.clone()))?;
    let config = lock(&app.config).clone();
    let mut running = lock(&app.running);
    *running = None;
    *lock(&app.fatal) = None;
    let client =
        Arc::new(Client::start(server, config.settings, "windows").map_err(|e| e.to_string())?);
    let audio =
        Audio::start(client.clone(), &config.input, &config.output).map_err(|e| e.to_string())?;
    *running = Some(Running { audio, client });
    Ok(())
}

#[tauri::command(async)]
fn stop(app: State<App>) {
    *lock(&app.running) = None;
    *lock(&app.fatal) = None;
}

#[tauri::command(async)]
fn status(app: State<App>) -> Value {
    let mut running = lock(&app.running);
    let mut fatal = lock(&app.fatal);
    if let Some(ended) = running
        .as_ref()
        .map(|r| r.client.snapshot())
        .filter(|s| s.fatal.is_some())
    {
        (*running, *fatal) = (None, Some(ended));
    }
    json!({
        "converting": running.is_some(),
        "snapshot": running.as_ref().map(|r| r.client.snapshot()).or(fatal.clone()),
        "audio_error": running.as_ref().and_then(|r| r.audio.error()),
        "levels": running.as_ref().map(|r| r.client.levels()).unwrap_or_default(),
        "upload": app.uploads.status(),
    })
}

/// 关闭窗口后继续在托盘运行，再次打开时重新创建窗口。
fn show(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
        return;
    }
    let app = app.clone();
    // 在事件回调里创建窗口会死锁。
    std::thread::spawn(move || {
        let _ = WebviewWindowBuilder::new(&app, "main", WebviewUrl::default())
            .title("cloud-rvc")
            .inner_size(880.0, 760.0)
            .min_inner_size(380.0, 480.0)
            .build();
    });
}

fn main() {
    // 低 10 位是主语言，4 为中文
    use_english(unsafe { GetUserDefaultUILanguage() } & 0x3ff != 4);
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .invoke_handler(tauri::generate_handler![
            get_config,
            get_devices,
            set_config,
            login,
            server_state,
            delete_file,
            service,
            reset,
            upload,
            upload_cancel,
            start,
            stop,
            status
        ])
        .setup(|app| {
            let path = app.path().app_local_data_dir()?.join("client.dat");
            app.manage(App {
                config: Mutex::new(Config::load(&path)),
                path,
                running: Mutex::default(),
                fatal: Mutex::default(),
                uploads: Uploads::default(),
            });
            let open = MenuItem::with_id(app, "open", tr("打开"), true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", tr("退出"), true, None::<&str>)?;
            TrayIconBuilder::new()
                .icon(
                    app.default_window_icon()
                        .expect("icon is compiled in")
                        .clone(),
                )
                .tooltip("cloud-rvc")
                .menu(&Menu::with_items(app, &[&open, &quit])?)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "quit" => app.exit(0),
                    _ => show(app),
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show(tray.app_handle());
                    }
                })
                .build(app)?;
            show(app.handle());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to start")
        .run(|app, event| match event {
            // 关闭最后一个窗口时留在托盘。
            RunEvent::ExitRequested {
                code: None, api, ..
            } => api.prevent_exit(),
            RunEvent::Exit => *lock(&app.state::<App>().running) = None,
            _ => {}
        });
}
