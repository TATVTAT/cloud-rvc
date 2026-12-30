use serde::{Deserialize, Serialize};

/// 降噪的算法。
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Denoiser {
    Dpdfnet,
    Torchgate,
}

/// 变声参数，由客户端保存。
#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Params {
    pub threshold: f32,
    pub pitch: f32,
    pub formant: f32,
    pub index_rate: f32,
    pub rms_mix: f32,
    pub block_ms: u32,
    pub crossfade_ms: u32,
    pub extra_ms: u32,
    pub input_denoise: bool,
    pub output_denoise: bool,
    pub input_denoiser: Denoiser,
    pub output_denoiser: Denoiser,
}

impl Default for Params {
    /// 与 RVC 官方实时界面的默认值相同。
    fn default() -> Self {
        Self {
            threshold: -60.0,
            pitch: 0.0,
            formant: 0.0,
            index_rate: 0.0,
            rms_mix: 0.0,
            block_ms: 250,
            crossfade_ms: 50,
            extra_ms: 2500,
            input_denoise: false,
            output_denoise: false,
            input_denoiser: Denoiser::Dpdfnet,
            output_denoiser: Denoiser::Torchgate,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    /// 为空时沿用服务器当前的模型。
    pub model: String,
    /// "auto"、""（不使用）或文件名。
    pub index: String,
    pub params: Params,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            model: String::new(),
            index: "auto".into(),
            params: Params::default(),
        }
    }
}
