use std::path::Path;

use cloud_rvc_core::{Server, Settings};
use serde::{Deserialize, Serialize};
use windows::Win32::Foundation::{LocalFree, HLOCAL};
use windows::Win32::Security::Cryptography::{
    CryptProtectData, CryptUnprotectData, CRYPT_INTEGER_BLOB,
};

#[derive(Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Config {
    /// 包含服务器密钥和 SSH 密码，文件按当前 Windows 用户加密。
    pub server: Option<Server>,
    /// 设备 ID，为空时使用系统默认设备。
    pub input: String,
    pub output: String,
    pub settings: Settings,
}

impl Config {
    pub fn load(path: &Path) -> Self {
        std::fs::read(path)
            .ok()
            .and_then(|data| crypt(&data, false))
            .and_then(|data| serde_json::from_slice(&data).ok())
            .unwrap_or_default()
    }

    pub fn save(&self, path: &Path) -> Result<(), String> {
        let data = serde_json::to_vec(self).map_err(|e| e.to_string())?;
        let data = crypt(&data, true).ok_or("无法加密设置")?;
        let write = || {
            std::fs::create_dir_all(path.parent().unwrap())?;
            let temp = path.with_extension("tmp");
            std::fs::write(&temp, data)?;
            std::fs::rename(temp, path)
        };
        write().map_err(|e: std::io::Error| format!("无法保存设置：{e}"))
    }
}

fn crypt(data: &[u8], protect: bool) -> Option<Vec<u8>> {
    let input = CRYPT_INTEGER_BLOB {
        cbData: data.len() as u32,
        pbData: data.as_ptr() as *mut u8,
    };
    let mut output = CRYPT_INTEGER_BLOB::default();
    unsafe {
        if protect {
            CryptProtectData(&input, None, None, None, None, 0, &mut output)
        } else {
            CryptUnprotectData(&input, None, None, None, None, 0, &mut output)
        }
        .ok()?;
        let result = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(Some(HLOCAL(output.pbData as _)));
        Some(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn survives_a_round_trip_and_garbage() {
        let path = std::env::temp_dir()
            .join(format!("cloud-rvc-test-{}", std::process::id()))
            .join("client.dat");
        let mut config = Config {
            server: Some(Server {
                host: "host".into(),
                port: 1,
                key: "secret".into(),
                pin: "00".into(),
                ssh: None,
                id: "id".into(),
            }),
            ..Default::default()
        };
        config.settings.params.pitch = 12.0;
        config.save(&path).unwrap();
        config.save(&path).unwrap();
        assert!(Config::load(&path) == config);
        assert!(!std::fs::read(&path)
            .unwrap()
            .windows(6)
            .any(|w| w == b"secret"));
        std::fs::write(&path, "garbage").unwrap();
        assert!(Config::load(&path) == Config::default());
        std::fs::remove_dir_all(path.parent().unwrap()).unwrap();
    }
}
