//! WASAPI 共享模式的录音和播放。
//!
//! 播放线程只写入 [`Client::play`] 的结果，录音线程只调用 [`Client::capture`]。

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{sleep, JoinHandle};
use std::time::{Duration, Instant};

use cloud_rvc_core::{Client, FRAME, RATE};
use serde::Serialize;
use wasapi::{
    Device, DeviceEnumerator, Direction, SampleType, StreamMode, WasapiError, WaveFormat,
};
use windows::core::w;
use windows::Win32::System::Com::{CoInitializeEx, COINIT_MULTITHREADED};
use windows::Win32::System::Threading::AvSetMmThreadCharacteristicsW;

const BUFFER_HNS: i64 = 200_000; // 20 ms

#[derive(Serialize)]
pub struct DeviceInfo {
    pub id: String,
    pub name: String,
}

pub fn devices(input: bool) -> Vec<DeviceInfo> {
    init_com();
    let list = || -> Result<Vec<DeviceInfo>, WasapiError> {
        let all = DeviceEnumerator::new()?.get_device_collection(direction(input))?;
        let mut found = Vec::new();
        for i in 0..all.get_nbr_devices()? {
            let device = all.get_device_at_index(i)?;
            found.push(DeviceInfo {
                id: device.get_id()?,
                name: device.get_friendlyname()?,
            });
        }
        Ok(found)
    };
    list().unwrap_or_default()
}

#[derive(Default)]
struct Shared {
    stop: AtomicBool,
    errors: Mutex<[Option<String>; 2]>,
}

/// 正在使用的音频设备，断开后每秒重试。
pub struct Audio {
    shared: Arc<Shared>,
    threads: Vec<JoinHandle<()>>,
}

impl Audio {
    pub fn start(client: Arc<Client>, input: &str, output: &str) -> std::io::Result<Self> {
        let mut audio = Self {
            shared: Arc::default(),
            threads: Vec::new(),
        };
        for (is_input, id) in [(true, input.to_string()), (false, output.to_string())] {
            let (shared, client) = (audio.shared.clone(), client.clone());
            let name = if is_input {
                "cloud-rvc-mic"
            } else {
                "cloud-rvc-speaker"
            };
            audio.threads.push(
                std::thread::Builder::new()
                    .name(name.into())
                    .spawn(move || {
                        init_com();
                        let mut task = 0;
                        // 游戏占满处理器时仍优先处理音频。
                        let _ =
                            unsafe { AvSetMmThreadCharacteristicsW(w!("Pro Audio"), &mut task) };
                        while !shared.stop.load(Ordering::Relaxed) {
                            let result = if is_input {
                                capture(&shared, &client, &id)
                            } else {
                                render(&shared, &client, &id)
                            };
                            if let Err(e) = result {
                                shared.error(is_input, Some(describe(is_input, &e)));
                                for _ in 0..10 {
                                    if !shared.stop.load(Ordering::Relaxed) {
                                        sleep(Duration::from_millis(100));
                                    }
                                }
                            }
                        }
                    })?,
            );
        }
        Ok(audio)
    }

    pub fn error(&self) -> Option<String> {
        self.shared
            .errors
            .lock()
            .unwrap()
            .iter()
            .flatten()
            .next()
            .cloned()
    }
}

impl Drop for Audio {
    fn drop(&mut self) {
        self.shared.stop.store(true, Ordering::Relaxed);
        for thread in self.threads.drain(..) {
            let _ = thread.join();
        }
    }
}

impl Shared {
    fn error(&self, is_input: bool, text: Option<String>) {
        self.errors.lock().unwrap()[!is_input as usize] = text;
    }
}

fn init_com() {
    // 线程已初始化 COM 时会失败，可忽略。
    let _ = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
}

fn direction(input: bool) -> Direction {
    if input {
        Direction::Capture
    } else {
        Direction::Render
    }
}

fn describe(is_input: bool, e: &WasapiError) -> String {
    let what = if is_input {
        "输入设备"
    } else {
        "输出设备"
    };
    if e.to_string().contains("0x80070490") {
        return format!("未找到{what}");
    }
    let hint = if is_input {
        "。请检查设备连接和麦克风权限"
    } else {
        ""
    };
    format!("{what}不可用（{e}）{hint}")
}

/// 选择“系统默认”时，检查默认设备是否已更换，如插入了耳机。
struct Follow {
    input: bool,
    /// 正在使用的默认设备，指定了设备时为 None。
    current: Option<String>,
    checked: Instant,
}

impl Follow {
    fn moved(&mut self) -> bool {
        let Some(current) = &self.current else {
            return false;
        };
        if self.checked.elapsed() < Duration::from_secs(1) {
            return false;
        }
        self.checked = Instant::now();
        let now = DeviceEnumerator::new()
            .and_then(|all| all.get_default_device(direction(self.input)))
            .and_then(|device| device.get_id());
        now.is_ok_and(|id| id != *current)
    }
}

fn open(id: &str, input: bool) -> Result<(wasapi::AudioClient, Follow), WasapiError> {
    let all = DeviceEnumerator::new()?;
    let (device, current): (Device, _) = if id.is_empty() {
        let device = all.get_default_device(direction(input))?;
        let current = device.get_id()?;
        (device, Some(current))
    } else {
        (all.get_device(id)?, None)
    };
    let mut client = device.get_iaudioclient()?;
    // 由 Windows 转换为设备的格式。
    let format = WaveFormat::new(16, 16, SampleType::Int, RATE, 1, None);
    let mode = StreamMode::EventsShared {
        autoconvert: true,
        buffer_duration_hns: BUFFER_HNS,
    };
    client.initialize_client(&format, direction(input), mode, None)?;
    let follow = Follow {
        input,
        current,
        checked: Instant::now(),
    };
    Ok((client, follow))
}

fn capture(shared: &Shared, client: &Client, id: &str) -> Result<(), WasapiError> {
    let (device, mut follow) = open(id, true)?;
    let event = device.set_get_eventhandle()?;
    let reader = device.get_audiocaptureclient()?;
    device.start_stream()?;
    shared.error(true, None);
    let mut bytes = Vec::new();
    let mut pcm: Vec<i16> = Vec::with_capacity(4 * FRAME);
    let mut quiet = 0;
    // 默认设备更换后返回，由调用者重新打开
    while !shared.stop.load(Ordering::Relaxed) && !follow.moved() {
        match event.wait_for_event(200) {
            Ok(()) => quiet = 0,
            Err(e) if quiet >= 10 => return Err(e),
            Err(_) => quiet += 1,
        }
        while let Some(frames @ 1..) = reader.get_next_packet_size()? {
            bytes.resize(frames as usize * 2, 0);
            let (read, _) = reader.read_from_device(&mut bytes)?;
            pcm.extend(
                bytes[..read as usize * 2]
                    .as_chunks()
                    .0
                    .iter()
                    .map(|b| i16::from_le_bytes(*b)),
            );
        }
        let whole = pcm.len() / FRAME * FRAME;
        for frame in pcm.as_chunks::<FRAME>().0 {
            client.capture(frame);
        }
        pcm.drain(..whole);
    }
    device.stop_stream()
}

fn render(shared: &Shared, client: &Client, id: &str) -> Result<(), WasapiError> {
    let (device, mut follow) = open(id, false)?;
    let event = device.set_get_eventhandle()?;
    let writer = device.get_audiorenderclient()?;
    let mut pcm = Vec::new();
    let mut fill = || -> Result<(), WasapiError> {
        pcm.resize(device.get_available_space_in_frames()? as usize, 0);
        client.play(&mut pcm);
        let bytes: Vec<u8> = pcm.iter().flat_map(|s| s.to_le_bytes()).collect();
        writer.write_to_device(&bytes, None)
    };
    fill()?;
    device.start_stream()?;
    shared.error(false, None);
    let mut quiet = 0;
    while !shared.stop.load(Ordering::Relaxed) && !follow.moved() {
        match event.wait_for_event(200) {
            Ok(()) => quiet = 0,
            Err(e) if quiet >= 10 => return Err(e),
            Err(_) => {
                quiet += 1;
                continue;
            }
        }
        fill()?;
    }
    device.stop_stream()
}
