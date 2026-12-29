//! 测试工具：按实际速度发送 48 kHz 单声道 WAV，并保存播放结果。
//!
//! cloud-rvc-file login.json in.wav out.wav [settings.json]
use std::time::{Duration, Instant};

use cloud_rvc_core::{login, Client, Server, Settings, FRAME, RATE};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [access, input, output, rest @ ..] = &args[..] else {
        return Err("usage: cloud-rvc-file login.json in.wav out.wav [settings.json]".into());
    };
    let settings: Settings = match rest.first() {
        Some(path) => serde_json::from_str(&std::fs::read_to_string(path)?)?,
        None => Settings::default(),
    };
    let wav = std::fs::read(input)?;
    let pcm: Vec<i16> = wav[44..]
        .as_chunks()
        .0
        .iter()
        .map(|b| i16::from_le_bytes(*b))
        .collect();

    let access: serde_json::Value = serde_json::from_slice(&std::fs::read(access)?)?;
    let server: Server = match access["password"].as_str() {
        Some(password) => match login(access["address"].as_str().unwrap_or(""), password) {
            Ok(server) => server,
            Err(e) => {
                println!("LOGIN {}", serde_json::to_string(&e)?);
                return Ok(());
            }
        },
        None => serde_json::from_value(access)?,
    };
    let client = Client::start(server, settings.clone(), "file")?;
    let began = Instant::now();
    let mut steady = 0;
    while steady < 15 {
        let s = client.snapshot();
        if let Some(reason) = s.fatal {
            println!("FATAL {reason} relogin {}", s.relogin);
            return Ok(());
        }
        if began.elapsed() > Duration::from_secs(60) {
            println!("TIMEOUT {} {} {}", s.message, s.engine, s.engine_error);
            return Ok(());
        }
        steady = if s.connected && s.engine == "ready" {
            steady + 1
        } else {
            0
        };
        std::thread::sleep(Duration::from_millis(100));
    }
    let loaded = began.elapsed().as_secs_f32();

    let (mut played, mut delays) = (Vec::with_capacity(pcm.len()), Vec::new());
    let start = Instant::now();
    for (i, frame) in pcm.as_chunks::<FRAME>().0.iter().enumerate() {
        std::thread::sleep(
            (start + Duration::from_millis(20 * (i as u64 + 1)))
                .saturating_duration_since(Instant::now()),
        );
        client.capture(frame);
        let mut out = [0i16; FRAME];
        client.play(&mut out);
        played.extend_from_slice(&out);
        if i % 5 == 0 {
            delays.extend(client.snapshot().delay_ms);
        }
    }
    delays.sort_unstable();
    let at = |q: usize| {
        delays
            .get(delays.len() * q / 100)
            .map_or("-".into(), |d| d.to_string())
    };
    let s = client.snapshot();
    println!(
        "OK loaded {loaded:.1}s delay {} p95 {} rtt {:?} underruns {} reconnects {} infer {} model {} notice {:?}",
        at(50), at(95), s.rtt_ms, s.underruns, s.reconnects, s.infer_ms, s.model, s.notice
    );
    let bytes: Vec<u8> = played.iter().flat_map(|x| x.to_le_bytes()).collect();
    let mut out = Vec::with_capacity(44 + bytes.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + bytes.len() as u32).to_le_bytes());
    out.extend_from_slice(b"WAVEfmt \x10\0\0\0\x01\0\x01\0");
    out.extend_from_slice(&(RATE as u32).to_le_bytes());
    out.extend_from_slice(&(RATE as u32 * 2).to_le_bytes());
    out.extend_from_slice(b"\x02\0\x10\0data");
    out.extend_from_slice(&(bytes.len() as u32).to_le_bytes());
    out.extend_from_slice(&bytes);
    std::fs::write(output, out)?;
    Ok(())
}
