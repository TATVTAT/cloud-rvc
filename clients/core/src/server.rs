//! 登录和模型管理，均为阻塞调用。

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::StreamExt;
use hmac::{Hmac, Mac};
use http_body_util::{combinators::BoxBody, BodyExt, Full, Limited, StreamBody};
use hyper::body::{Bytes, Frame};
use hyper::client::conn::http1::{handshake, SendRequest};
use hyper::{Method, Request};
use hyper_util::rt::TokioIo;
use rustls::pki_types::ServerName;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::Sha256;
use spake2::{Ed25519Group, Identity, Password, Spake2};
use tokio::io::AsyncReadExt;
use tokio::net::TcpStream;
use tokio::time::timeout;
use tokio_rustls::TlsConnector;

use crate::protocol::VERSION;
use crate::tls::{self, Seen};

const DEFAULT_PORT: u16 = 8443;
const WAIT: Duration = Duration::from_secs(8);
/// 与服务端 login.py 保持一致。
const LETTERS: &str = "abcdefghjkmnpqrstuvwxyz23456789";

pub const RELOGIN: &str = "密码已更改，请重新登录";
pub const NEW_CERTIFICATE: &str = "服务器证书已更换，请重新登录";

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Server {
    /// IPv6 地址带方括号。
    pub host: String,
    pub port: u16,
    pub key: String,
    /// 服务器证书的 SHA-256。
    pub pin: String,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Error {
    pub message: String,
    pub relogin: bool,
    /// 密码错误导致登录失败。
    pub password: bool,
}

impl From<String> for Error {
    fn from(message: String) -> Self {
        Self {
            message,
            relogin: false,
            password: false,
        }
    }
}
impl From<&str> for Error {
    fn from(message: &str) -> Self {
        message.to_string().into()
    }
}

/// 支持 IP、域名、host:port 和粘贴的网址。
fn parse_address(text: &str) -> Option<(String, u16)> {
    let text: String = text.split_whitespace().collect();
    let text = text.split_once("://").map_or(&text[..], |(_, rest)| rest);
    let text = text.split(['/', '?', '#']).next()?;
    let bare_v6 = text.parse::<std::net::Ipv6Addr>().is_ok();
    let url = url::Url::parse(&if bare_v6 {
        format!("x-rvc://[{text}]")
    } else {
        format!("https://{text}")
    })
    .ok()?;
    if !url.username().is_empty() || url.password().is_some() {
        return None;
    }
    // url 库会省略 https 的默认端口 443。
    let port = if text.ends_with(":443") && !bare_v6 {
        Some(443)
    } else {
        url.port()
    };
    let host = url.host_str().filter(|h| !h.is_empty())?;
    Some((host.to_string(), port.unwrap_or(DEFAULT_PORT)))
}

/// 自动生成的密码不区分大小写，可省略连字符。
fn canonical(password: &str) -> String {
    let password = password.trim();
    let plain: String = password
        .chars()
        .filter(|c| *c != '-' && !c.is_whitespace())
        .flat_map(char::to_lowercase)
        .collect();
    if plain.len() == 12 && plain.chars().all(|c| LETTERS.contains(c)) {
        plain
    } else {
        password.into()
    }
}

fn proof(key: &[u8], side: &str, pin: &str) -> Hmac<Sha256> {
    let mut mac = Hmac::<Sha256>::new_from_slice(key).expect("any length is fine");
    mac.update(format!("cloud-rvc {side} {pin}").as_bytes());
    mac
}

pub(crate) fn to_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn from_hex(text: &str) -> Option<Vec<u8>> {
    let digits: Option<Vec<u8>> = text
        .chars()
        .map(|c| c.to_digit(16).map(|d| d as u8))
        .collect();
    let digits = digits?;
    (digits.len() % 2 == 0).then(|| digits.chunks(2).map(|d| d[0] << 4 | d[1]).collect())
}

type Body = BoxBody<Bytes, std::io::Error>;

struct Http {
    sender: SendRequest<Body>,
    host: String,
    auth: Option<String>,
}

impl Http {
    /// `pin` 为 None 时接受任意证书，由登录过程验证。
    async fn open(host: &str, port: u16, pin: Option<&str>) -> Result<(Self, Arc<Seen>), Error> {
        let tcp = timeout(WAIT, connect(host, port))
            .await
            .map_err(|_| Error::from("连接超时，请检查服务和防火墙"))??;
        let (config, seen) = tls::config(pin);
        let name = ServerName::try_from(host.trim_matches(['[', ']']).to_string())
            .map_err(|_| Error::from("地址格式不正确"))?;
        let not_ours = || Error::from("不是 cloud-rvc 服务，请检查端口");
        let tls = match timeout(
            WAIT,
            TlsConnector::from(Arc::new(config)).connect(name, tcp),
        )
        .await
        {
            Ok(Ok(tls)) => tls,
            _ if seen.mismatch() => {
                return Err(Error {
                    relogin: true,
                    ..NEW_CERTIFICATE.into()
                })
            }
            _ => return Err(not_ours()),
        };
        let (sender, connection) = handshake(TokioIo::new(tls)).await.map_err(|_| not_ours())?;
        tokio::spawn(connection);
        Ok((
            Self {
                sender,
                host: format!("{host}:{port}"),
                auth: None,
            },
            seen,
        ))
    }

    async fn send(
        &mut self,
        method: Method,
        path: &str,
        body: Body,
        length: Option<u64>,
    ) -> Result<(u16, Value), Error> {
        let lost = |_| Error::from("连接已断开");
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("Host", &self.host);
        if let Some(auth) = &self.auth {
            request = request.header("Authorization", auth);
        }
        if let Some(length) = length {
            request = request.header("Content-Length", length);
        }
        let request = request.body(body).map_err(|e| Error::from(e.to_string()))?;
        let answer = self.sender.send_request(request).await.map_err(lost)?;
        let status = answer.status().as_u16();
        let bytes = Limited::new(answer.into_body(), 4 << 20)
            .collect()
            .await
            .map_err(|_| Error::from("连接已断开"))?
            .to_bytes();
        Ok((status, serde_json::from_slice(&bytes).unwrap_or_default()))
    }

    async fn json(
        &mut self,
        method: Method,
        path: &str,
        body: Option<Value>,
    ) -> Result<(u16, Value), Error> {
        let bytes = body.map(|b| b.to_string()).unwrap_or_default();
        let body = Full::new(Bytes::from(bytes))
            .map_err(|e| match e {})
            .boxed();
        timeout(WAIT, self.send(method, path, body, None))
            .await
            .map_err(|_| Error::from("服务器没有响应"))?
    }
}

pub(crate) async fn connect(host: &str, port: u16) -> Result<TcpStream, Error> {
    let addresses = tokio::net::lookup_host(format!("{host}:{port}"))
        .await
        .map_err(|_| Error::from("无法解析地址"))?;
    let mut last = Error::from("无法解析地址");
    for address in addresses {
        match TcpStream::connect(address).await {
            Ok(tcp) => {
                let _ = tcp.set_nodelay(true);
                return Ok(tcp);
            }
            Err(e) if e.kind() == std::io::ErrorKind::ConnectionRefused => {
                last = "连接被拒绝，请检查端口和服务".into()
            }
            Err(e) if e.kind() == std::io::ErrorKind::TimedOut => {
                last = "连接超时，请检查服务和防火墙".into()
            }
            Err(_) => last = "无法连接，请检查网络和地址".into(),
        }
    }
    Err(last)
}

/// 调用方可能已在异步环境中，因此在独立线程中运行。
fn block<T: Send>(
    work: impl std::future::Future<Output = Result<T, Error>> + Send,
) -> Result<T, Error> {
    std::thread::scope(|scope| {
        let thread = scope.spawn(|| {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .map_err(|e| Error::from(e.to_string()))?;
            let result = runtime.block_on(work);
            runtime.shutdown_background();
            result
        });
        thread.join().unwrap_or_else(|_| Err("程序内部错误".into()))
    })
}

fn checked((status, answer): (u16, Value)) -> Result<Value, Error> {
    match status {
        200 => Ok(answer),
        401 => Err(Error {
            relogin: true,
            ..RELOGIN.into()
        }),
        _ => Err(answer["error"]
            .as_str()
            .map_or_else(|| format!("服务器返回 {status}"), String::from)
            .into()),
    }
}

async fn in_time<T>(work: impl std::future::Future<Output = Result<T, Error>>) -> Result<T, Error> {
    timeout(Duration::from_secs(15), work)
        .await
        .unwrap_or_else(|_| Err("服务器没有响应".into()))
}

/// 用密码换取密钥，密码本身不会发送。
pub fn login(address: &str, password: &str) -> Result<Server, Error> {
    let (host, port) = parse_address(address).ok_or("地址格式不正确")?;
    let not_ours = "不是 cloud-rvc 服务，请检查端口";
    let wrong = |message: &str| Error {
        password: true,
        ..message.into()
    };
    block(in_time(async {
        let (mut http, seen) = Http::open(&host, port, None).await?;
        let pin = seen.fingerprint().ok_or(not_ours)?;
        let (status, hello) = http
            .json(Method::GET, "/v1/hello", None)
            .await
            .map_err(|_| not_ours)?;
        if status != 200 || hello["app"] != "cloud-rvc" {
            return Err(not_ours.into());
        }
        match hello["v"].as_u64() {
            Some(VERSION) => {}
            Some(v) if v > VERSION => return Err("客户端版本过低，请更新".into()),
            _ => return Err("服务端版本过低，请更新".into()),
        }
        let (side, message) = Spake2::<Ed25519Group>::start_a(
            &Password::new(canonical(password).as_bytes()),
            &Identity::new(b"cloud-rvc client"),
            &Identity::new(b"cloud-rvc server"),
        );
        let (status, answer) = http
            .json(
                Method::POST,
                "/v1/login",
                Some(json!({ "message": to_hex(&message) })),
            )
            .await?;
        if status == 429 {
            return Err(wrong("尝试次数过多，请 5 分钟后重试"));
        }
        let answer = checked((status, answer))?;
        let theirs = answer["message"]
            .as_str()
            .and_then(from_hex)
            .ok_or(not_ours)?;
        let key = side.finish(&theirs).map_err(|_| not_ours)?;
        let mine = to_hex(&proof(&key, "client", &pin).finalize().into_bytes());
        let (status, answer) = http
            .json(
                Method::POST,
                "/v1/login/confirm",
                Some(json!({ "id": answer["id"], "proof": mine })),
            )
            .await?;
        if status == 403 {
            return Err(wrong("密码错误"));
        }
        let answer = checked((status, answer))?;
        let theirs = answer["proof"]
            .as_str()
            .and_then(from_hex)
            .ok_or(not_ours)?;
        // 通过后才能确认服务器知道密码，且证书没有被替换。
        proof(&key, "server", &pin)
            .verify_slice(&theirs)
            .map_err(|_| wrong("服务器身份验证失败"))?;
        let key = answer["key"]
            .as_str()
            .filter(|k| !k.is_empty() && k.bytes().all(|b| b.is_ascii_graphic()))
            .ok_or(not_ours)?;
        Ok(Server {
            host: host.clone(),
            port,
            key: key.into(),
            pin,
        })
    }))
}

fn quote(name: &str) -> String {
    url::form_urlencoded::byte_serialize(name.as_bytes()).collect()
}

impl Server {
    pub fn address(&self) -> String {
        format!("{}:{}", self.host, self.port)
    }

    async fn open(&self) -> Result<Http, Error> {
        let (mut http, _) = Http::open(&self.host, self.port, Some(&self.pin)).await?;
        http.auth = Some(format!("Bearer {}", self.key));
        Ok(http)
    }

    pub fn state(&self) -> Result<Value, Error> {
        block(in_time(async {
            checked(
                self.open()
                    .await?
                    .json(Method::GET, "/v1/state", None)
                    .await?,
            )
        }))
    }

    pub fn delete(&self, name: &str) -> Result<(), Error> {
        let path = format!("/v1/files?name={}", quote(name));
        block(in_time(async {
            checked(self.open().await?.json(Method::DELETE, &path, None).await?)
        }))
        .map(|_| ())
    }

    fn upload(&self, file: &Path, name: &str, progress: &Progress) -> Result<(), Error> {
        let path = format!("/v1/files?name={}", quote(name));
        block(async {
            let unreadable = |e: std::io::Error| Error::from(format!("无法读取文件（{e}）"));
            let file = tokio::fs::File::open(file).await.map_err(unreadable)?;
            let size = file.metadata().await.map_err(unreadable)?.len();
            progress.size.store(size, Ordering::Relaxed);
            progress.sent.store(0, Ordering::Relaxed);
            let sent = progress.sent.clone();
            let chunks = futures_util::stream::unfold(file, move |mut file| {
                let sent = sent.clone();
                async move {
                    let mut chunk = vec![0; 64 * 1024];
                    match file.read(&mut chunk).await {
                        Ok(0) => None,
                        Ok(n) => {
                            chunk.truncate(n);
                            sent.fetch_add(n as u64, Ordering::Relaxed);
                            Some((Ok(Frame::data(Bytes::from(chunk))), file))
                        }
                        Err(e) => Some((Err(e), file)),
                    }
                }
            });
            let mut http = self.open().await?;
            let body = BodyExt::boxed(StreamBody::new(chunks.boxed_sync()));
            let answer = tokio::select! {
                answer = http.send(Method::POST, &path, body, Some(size)) => answer?,
                reason = progress.stopped() => return Err(reason),
            };
            checked(answer).map(|_| ())
        })
    }
}

trait BoxedSync: futures_util::Stream + Sized + Send + 'static {
    /// 请求体要求 Sync。
    fn boxed_sync(self) -> SyncStream<Self::Item> {
        SyncStream(Mutex::new(self.boxed()))
    }
}
impl<S: futures_util::Stream + Send + 'static> BoxedSync for S {}

struct SyncStream<T>(Mutex<futures_util::stream::BoxStream<'static, T>>);

impl<T> futures_util::Stream for SyncStream<T> {
    type Item = T;
    fn poll_next(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<T>> {
        self.0
            .get_mut()
            .unwrap_or_else(|e| e.into_inner())
            .poll_next_unpin(cx)
    }
}

#[derive(Default)]
struct Progress {
    size: AtomicU64,
    sent: Arc<AtomicU64>,
    cancel: AtomicBool,
}

impl Progress {
    /// 取消或长时间没有进展时返回。
    async fn stopped(&self) -> Error {
        let (mut last, mut still) = (0, 0);
        loop {
            tokio::time::sleep(Duration::from_millis(100)).await;
            if self.cancel.load(Ordering::Relaxed) {
                return "已取消".into();
            }
            let sent = self.sent.load(Ordering::Relaxed);
            still = if sent == last { still + 1 } else { 0 };
            last = sent;
            if still > 300 {
                return "上传超时".into();
            }
        }
    }
}

#[derive(Clone, Default, Serialize)]
pub struct UploadStatus {
    pub active: bool,
    pub name: String,
    pub percent: u32,
    pub done: Vec<String>,
    pub failure: Option<String>,
}

#[derive(Clone, Default)]
pub struct Uploads {
    status: Arc<Mutex<UploadStatus>>,
    progress: Arc<Mutex<Arc<Progress>>>,
}

impl Uploads {
    pub fn start(&self, server: Server, files: Vec<PathBuf>) -> Result<(), String> {
        let name = |p: &Path| {
            p.file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_default()
        };
        let mut status = self.status.lock().unwrap();
        if status.active {
            return Err("正在上传".into());
        }
        *status = UploadStatus {
            active: true,
            name: files.first().map(|p| name(p)).unwrap_or_default(),
            ..Default::default()
        };
        let progress = Arc::new(Progress::default());
        *self.progress.lock().unwrap() = progress.clone();
        let shared = self.status.clone();
        std::thread::spawn(move || {
            for file in &files {
                let name = name(file);
                shared.lock().unwrap().name = name.clone();
                match server.upload(file, &name, &progress) {
                    Ok(()) => shared.lock().unwrap().done.push(name),
                    Err(e) => {
                        shared.lock().unwrap().failure = Some(e.message);
                        break;
                    }
                }
            }
            shared.lock().unwrap().active = false;
        });
        Ok(())
    }

    pub fn cancel(&self) {
        self.progress
            .lock()
            .unwrap()
            .cancel
            .store(true, Ordering::Relaxed);
    }

    pub fn status(&self) -> UploadStatus {
        let mut status = self.status.lock().unwrap().clone();
        let progress = self.progress.lock().unwrap();
        let size = progress.size.load(Ordering::Relaxed).max(1);
        // 服务器确认收到后才算 100%。
        status.percent = (progress.sent.load(Ordering::Relaxed) * 100 / size).min(99) as u32;
        status
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn addresses() {
        for (text, host, port) in [
            ("1.2.3.4", "1.2.3.4", 8443),
            (" 1.2.3.4 : 9000 ", "1.2.3.4", 9000),
            ("https://rvc.example.com/", "rvc.example.com", 8443),
            ("https://rvc.example.com:443/x?y", "rvc.example.com", 443),
            ("::1", "[::1]", 8443),
            ("2001:db8::443", "[2001:db8::443]", 8443),
            ("[2001:db8::1]:9000", "[2001:db8::1]", 9000),
            ("localhost:8443", "localhost", 8443),
        ] {
            assert_eq!(parse_address(text), Some((host.into(), port)), "{text}");
        }
        for bad in [
            "",
            "https://",
            "a b:c",
            "host:99999",
            "user@host",
            "[::1",
            ":8443",
        ] {
            assert_eq!(parse_address(bad), None, "{bad}");
        }
    }

    #[test]
    fn works_inside_another_runtime() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        assert_eq!(runtime.block_on(async { block(async { Ok(1) }) }), Ok(1));
    }

    #[test]
    fn passwords() {
        assert_eq!(canonical(" K7MW-p3xd 9hra "), "k7mwp3xd9hra");
        assert_eq!(canonical(" My-Pass word "), "My-Pass word");
        assert_eq!(canonical("K7MW-p3xd-9hr0"), "K7MW-p3xd-9hr0");
    }

    #[test]
    fn hex() {
        assert_eq!(from_hex(&to_hex(&[0, 171, 255])).unwrap(), [0, 171, 255]);
        assert!(from_hex("a").is_none() && from_hex("zz").is_none());
    }
}
