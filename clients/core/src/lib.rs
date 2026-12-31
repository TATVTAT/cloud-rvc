//! 客户端共用的部分：登录、连接、编解码、播放缓冲。
//!
//! [`Client::play`] 是唯一的音频输出，只返回变声结果或静音；
//! [`Client::capture`] 收到的麦克风声音只会发往服务器。

mod link;
mod playout;
mod protocol;
mod server;
mod settings;
mod ssh;
mod tls;
mod transport;
mod words;

pub use link::{Client, Snapshot};
pub use playout::Playout;
pub use protocol::{FRAME, RATE};
pub use server::{login, random_id, Error, Login, Server, Upload, UploadStatus, Uploads};
pub use settings::{Params, Settings};
pub use words::{english, tr, use_english};
