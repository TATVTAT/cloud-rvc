//! 登录和模型管理，均为阻塞调用。

use std::io::ErrorKind;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::future::BoxFuture;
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
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite};
use tokio::net::TcpStream;
use tokio::time::timeout;
use tokio_rustls::TlsConnector;

use crate::protocol::VERSION;
use crate::ssh::Ssh;
use crate::tls::{self, Seen};

const DEFAULT_PORT: u16 = 8443;
const LOCAL: &str = "127.0.0.1";
/// 命令不存在时的退出码。
const NOT_FOUND: u32 = 127;
const MISSING: &str = "未找到 cloud-rvc，Docker 部署请使用密码登录";
const WAIT: Duration = Duration::from_secs(8);
/// 与服务端 login.py 保持一致。
const LETTERS: &str = "abcdefghjkmnpqrstuvwxyz23456789";

const NOT_OURS: &str = "不是 cloud-rvc 服务，请检查端口";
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
    /// 经 SSH 连接时，host 是服务器本机，port、key 和 pin 在连上服务后填写。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ssh: Option<Ssh>,
    /// 本客户端的编号，断线重连时用于取回名额。
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub id: String,
}

/// 登录页填写的内容。
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Login {
    /// 登录方式，"password" 或 "ssh"。
    pub way: String,
    pub address: String,
    /// 端口和用户名仅用于 SSH 登录。
    pub port: u16,
    pub user: String,
    pub password: String,
    /// 接受 SSH 服务器的新指纹。
    pub trust: bool,
}

/// 登录页上填写有误的一项。
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Field {
    #[default]
    Address,
    Port,
    User,
    Password,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Error {
    pub message: String,
    pub field: Field,
    /// 需要重新登录。
    pub relogin: bool,
    /// 服务未运行，可以经 SSH 启动。
    pub stopped: bool,
    /// SSH 服务器的指纹与上次登录时不同。
    pub changed: bool,
    /// 服务的登录信息已失效，经 SSH 连接时会自动更新。
    #[serde(skip)]
    pub(crate) stale: bool,
}

impl Error {
    pub fn relogin(message: &str) -> Self {
        Self {
            relogin: true,
            ..message.into()
        }
    }
    pub(crate) fn at(field: Field, message: &str) -> Self {
        Self {
            field,
            ..message.into()
        }
    }
    pub(crate) fn stale(message: &str) -> Self {
        Self {
            stale: true,
            ..Self::relogin(message)
        }
    }
}
impl From<String> for Error {
    fn from(message: String) -> Self {
        Self {
            message,
            ..Default::default()
        }
    }
}
impl From<&str> for Error {
    fn from(message: &str) -> Self {
        message.to_string().into()
    }
}

/// 支持 IP、域名、host:port 和粘贴的网址，没有写端口时使用 `default`。
pub(crate) fn parse_address(text: &str, default: u16) -> Option<(String, u16)> {
    let text: String = text.split_whitespace().collect();
    let text = text.replace('：', ":"); // 中文输入法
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
    Some((host.to_string(), port.unwrap_or(default)))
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

pub fn random_id() -> String {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).expect("system random is available");
    to_hex(&bytes)
}

fn from_hex(text: &str) -> Option<Vec<u8>> {
    let digits: Option<Vec<u8>> = text
        .chars()
        .map(|c| c.to_digit(16).map(|d| d as u8))
        .collect();
    let digits = digits?;
    (digits.len() % 2 == 0).then(|| digits.chunks(2).map(|d| d[0] << 4 | d[1]).collect())
}

pub(crate) trait Duplex: AsyncRead + AsyncWrite + Send + Unpin {}
impl<T: AsyncRead + AsyncWrite + Send + Unpin> Duplex for T {}

type Body = BoxBody<Bytes, std::io::Error>;

struct Http {
    sender: SendRequest<Body>,
    host: String,
    auth: Option<String>,
}

impl Http {
    /// `pin` 为 None 时接受任意证书，由登录过程验证。
    async fn open(
        server: &Server,
        pin: Option<&str>,
        shared: bool,
    ) -> Result<(Self, Arc<Seen>), Error> {
        let stream = server.reach(shared).await?;
        let (config, seen) = tls::config(pin);
        let name = ServerName::try_from(server.host.trim_matches(['[', ']']).to_string())
            .map_err(|_| Error::from("地址格式不正确"))?;
        let tls = match timeout(
            WAIT,
            TlsConnector::from(Arc::new(config)).connect(name, stream),
        )
        .await
        {
            Ok(Ok(tls)) => tls,
            _ if seen.mismatch() => return Err(Error::stale(NEW_CERTIFICATE)),
            _ => return Err(NOT_OURS.into()),
        };
        let (sender, connection) = handshake(TokioIo::new(tls)).await.map_err(|_| NOT_OURS)?;
        tokio::spawn(connection);
        Ok((
            Self {
                sender,
                host: format!("{}:{}", server.host, server.port),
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

/// `refused` 和 `silent` 是连接被拒绝和连接超时时返回的错误。
pub(crate) async fn connect(
    host: &str,
    port: u16,
    refused: Error,
    silent: Error,
) -> Result<TcpStream, Error> {
    let tried = timeout(WAIT, async {
        let mut last = Error::from("无法解析地址");
        let Ok(addresses) = tokio::net::lookup_host(format!("{host}:{port}")).await else {
            return Err(last);
        };
        for address in addresses {
            match TcpStream::connect(address).await {
                Ok(tcp) => {
                    let _ = tcp.set_nodelay(true);
                    return Ok(tcp);
                }
                Err(e) => {
                    last = match e.kind() {
                        ErrorKind::ConnectionRefused => refused.clone(),
                        ErrorKind::TimedOut => silent.clone(),
                        _ => "无法连接，请检查网络和地址".into(),
                    }
                }
            }
        }
        Err(last)
    });
    tried.await.unwrap_or_else(|_| Err(silent.clone()))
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
        401 => Err(Error::stale(RELOGIN)),
        _ => Err(answer["error"]
            .as_str()
            .map_or_else(|| format!("服务器返回 {status}"), String::from)
            .into()),
    }
}

async fn in_time<T>(work: impl std::future::Future<Output = Result<T, Error>>) -> Result<T, Error> {
    timeout(Duration::from_secs(30), work)
        .await
        .unwrap_or_else(|_| Err("服务器没有响应".into()))
}

/// 登录服务器，`known` 是上次登录的服务器，用于核对 SSH 指纹。
///
/// SSH 登录时，服务可以尚未运行。
pub fn login(form: &Login, known: Option<&Server>) -> Result<Server, Error> {
    let bad = "地址格式不正确";
    let id = known.map(|server| server.id.clone());
    let id = id.filter(|id| !id.is_empty()).unwrap_or_else(random_id);
    if form.way != "ssh" {
        let (host, port) = parse_address(&form.address, DEFAULT_PORT).ok_or(bad)?;
        return block(in_time(
            Server::at(host, port, None, id).sign_in(&form.password),
        ));
    }
    // 不含点的内容多半是误填的密码，不能发送给 DNS。
    let (host, port) = parse_address(&form.address, form.port)
        .filter(|(host, _)| host.contains(['.', ':']) || host == "localhost")
        .ok_or(bad)?;
    let known = known
        .and_then(|server| server.ssh.as_ref())
        .filter(|ssh| !form.trust && ssh.host == host && ssh.port == port);
    let ssh = Ssh {
        fingerprint: known.map_or(String::new(), |ssh| ssh.fingerprint.clone()),
        user: form.user.trim().into(),
        password: form.password.trim().into(),
        host,
        port,
    };
    block(in_time(async {
        let ssh = ssh.login().await?;
        match ssh.run("status").await?.0 {
            NOT_FOUND => Err(MISSING.into()),
            _ => Ok(Server::at(LOCAL.into(), 0, Some(ssh), id)),
        }
    }))
}

pub(crate) fn last_line(text: &str) -> Option<&str> {
    text.lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())
}

/// 命令失败的原因。启动失败时从日志里找最后一处报错。
fn reason(out: &str, err: &str) -> String {
    let mut line = last_line(err).or(last_line(out)).unwrap_or("命令执行失败");
    if line.starts_with("错误：启动失败") {
        let error = |line: &&str| line.contains("Error") || line.contains("错误");
        line = out
            .lines()
            .rev()
            .find(error)
            .unwrap_or("请查看 cloud-rvc logs");
    }
    let line = line.trim().trim_start_matches("错误：");
    line.chars().take(200).collect()
}

fn quote(name: &str) -> String {
    url::form_urlencoded::byte_serialize(name.as_bytes()).collect()
}

impl Server {
    fn at(host: String, port: u16, ssh: Option<Ssh>, id: String) -> Self {
        Self {
            host,
            port,
            key: String::new(),
            pin: String::new(),
            ssh,
            id,
        }
    }

    /// 旧版保存的登录信息没有编号。
    pub(crate) fn identify(&mut self) {
        if self.id.is_empty() {
            self.id = random_id();
        }
    }

    /// 登录方式。
    pub fn way(&self) -> &'static str {
        if self.ssh.is_some() {
            "ssh"
        } else {
            "password"
        }
    }

    /// 界面上显示的地址。
    pub fn address(&self) -> String {
        match &self.ssh {
            Some(ssh) => format!("{}@{}:{}", ssh.user, ssh.host, ssh.port),
            None => format!("{}:{}", self.host, self.port),
        }
    }

    /// QUIC 连接的地址。SSH 不能转发 UDP，直接连接 SSH 地址上的相同端口。
    pub(crate) fn udp_host(&self) -> &str {
        let host = self.ssh.as_ref().map_or(&self.host, |ssh| &ssh.host);
        host.trim_matches(['[', ']'])
    }

    /// 连接服务端口。`shared` 仅对 SSH 有效：声音和上传单独使用一条会话，互不影响。
    pub(crate) async fn reach(&self, shared: bool) -> Result<Box<dyn Duplex>, Error> {
        Ok(match &self.ssh {
            Some(ssh) => Box::new(ssh.dial(self.port, shared).await?),
            None => {
                let refused = "连接被拒绝，请检查端口和服务".into();
                let silent = "连接超时，请检查服务和防火墙".into();
                Box::new(connect(&self.host, self.port, refused, silent).await?)
            }
        })
    }

    /// 用密码换取密钥，密码本身不会发送。
    async fn sign_in(mut self, password: &str) -> Result<Self, Error> {
        let wrong = |message| Error::at(Field::Password, message);
        let (mut http, seen) = Http::open(&self, None, true).await?;
        let pin = seen.fingerprint().ok_or(NOT_OURS)?;
        let (status, hello) = http
            .json(Method::GET, "/v1/hello", None)
            .await
            .map_err(|_| NOT_OURS)?;
        if status != 200 || hello["app"] != "cloud-rvc" {
            return Err(NOT_OURS.into());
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
            .ok_or(NOT_OURS)?;
        let key = side.finish(&theirs).map_err(|_| NOT_OURS)?;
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
            .ok_or(NOT_OURS)?;
        // 通过后才能确认服务器知道密码，且证书没有被替换。
        proof(&key, "server", &pin)
            .verify_slice(&theirs)
            .map_err(|_| wrong("服务器身份验证失败"))?;
        self.key = answer["key"]
            .as_str()
            .filter(|k| !k.is_empty() && k.bytes().all(|b| b.is_ascii_graphic()))
            .ok_or(NOT_OURS)?
            .into();
        self.pin = pin;
        Ok(self)
    }

    /// 经 SSH 读取服务的端口和密码，重新登录服务。
    pub(crate) async fn renew(&mut self) -> Result<(), Error> {
        let ssh = self.ssh.clone().ok_or_else(|| Error::stale(RELOGIN))?;
        match ssh.run("status").await?.0 {
            0 => {}
            3 => {
                return Err(Error {
                    stopped: true,
                    ..Error::from("服务未运行")
                })
            }
            NOT_FOUND => return Err(MISSING.into()),
            _ => return Err("服务没有响应".into()),
        }
        let read = async |command| {
            let (code, out, err) = ssh.run(command).await?;
            // 登录脚本可能打印其他内容，只取最后一行。
            match last_line(&out) {
                Some(line) if code == 0 => Ok(line.to_string()),
                _ => Err(Error::from(reason(&out, &err))),
            }
        };
        let (port, password) = tokio::try_join!(read("port"), read("password"))?;
        let port = port.parse().map_err(|_| "无法读取服务端口")?;
        *self = Self::at(LOCAL.into(), port, Some(ssh), self.id.clone())
            .sign_in(&password)
            .await?;
        Ok(())
    }

    async fn open(&self, shared: bool) -> Result<Http, Error> {
        let (mut http, _) = Http::open(self, Some(&self.pin), shared).await?;
        http.auth = Some(format!("Bearer {}", self.key));
        Ok(http)
    }

    /// 经 SSH 连接时，服务的端口、密码或证书变化后自动重新登录，结果记录在 `self` 中。
    async fn request(&mut self, method: Method, path: &str) -> Result<Value, Error> {
        for _ in 0..2 {
            if self.key.is_empty() {
                self.renew().await?;
            }
            let answer = async {
                checked(
                    self.open(true)
                        .await?
                        .json(method.clone(), path, None)
                        .await?,
                )
            };
            match answer.await {
                Err(e) if e.stale && self.ssh.is_some() => self.key.clear(),
                answer => return answer,
            }
        }
        Err("服务没有响应".into())
    }

    pub fn state(&mut self) -> Result<Value, Error> {
        self.identify();
        let path = format!("/v1/state?id={}", self.id);
        block(in_time(self.request(Method::GET, &path)))
    }

    pub fn delete(&mut self, name: &str) -> Result<(), Error> {
        let path = format!("/v1/files?name={}", quote(name));
        block(in_time(self.request(Method::DELETE, &path))).map(|_| ())
    }

    /// 启动、停止或重启服务，仅支持经 SSH 连接的服务器。
    pub fn service(&self, action: &str) -> Result<(), Error> {
        let action = ["start", "stop", "restart"]
            .into_iter()
            .find(|known| *known == action)
            .ok_or("不支持的操作")?;
        let ssh = self.ssh.as_ref().ok_or("需要使用 SSH 登录")?;
        block(async {
            match ssh.run(action).await? {
                (0, ..) => Ok(()),
                (NOT_FOUND, ..) => Err(MISSING.into()),
                (_, out, err) => Err(reason(&out, &err).into()),
            }
        })
    }

    fn upload(&self, upload: Upload, progress: &Progress) -> Result<(), Error> {
        let path = format!("/v1/files?name={}", quote(&upload.name));
        block(async {
            let (size, file) = (upload.open)()
                .await
                .map_err(|e| Error::from(format!("无法读取文件（{e}）")))?;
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
            let mut http = self.open(false).await?;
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

type Opened = std::io::Result<(u64, Box<dyn AsyncRead + Send + Unpin>)>;

/// 等待上传的文件。
pub struct Upload {
    pub name: String,
    /// 返回文件大小和内容。
    pub open: Box<dyn FnOnce() -> BoxFuture<'static, Opened> + Send>,
}

impl From<PathBuf> for Upload {
    fn from(path: PathBuf) -> Self {
        let name = path.file_name().unwrap_or_default();
        Self {
            name: name.to_string_lossy().into_owned(),
            open: Box::new(|| {
                Box::pin(async move {
                    let file = tokio::fs::File::open(path).await?;
                    let size = file.metadata().await?.len();
                    Ok((size, Box::new(file) as _))
                })
            }),
        }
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
            if still > 600 {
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
    pub fn start(&self, mut server: Server, files: Vec<Upload>) -> Result<(), String> {
        let mut status = self.status.lock().unwrap();
        if status.active {
            return Err("正在上传".into());
        }
        *status = UploadStatus {
            active: true,
            name: files.first().map(|f| f.name.clone()).unwrap_or_default(),
            ..Default::default()
        };
        let progress = Arc::new(Progress::default());
        *self.progress.lock().unwrap() = progress.clone();
        let shared = self.status.clone();
        std::thread::spawn(move || {
            for file in files {
                let name = file.name.clone();
                shared.lock().unwrap().name = name.clone();
                // 先查询状态，确认登录信息有效。
                let sent = server.state().and_then(|_| server.upload(file, &progress));
                match sent {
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
            ("1.2.3.4：9000", "1.2.3.4", 9000),
        ] {
            let found = parse_address(text, DEFAULT_PORT);
            assert_eq!(found, Some((host.into(), port)), "{text}");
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
            assert_eq!(parse_address(bad, DEFAULT_PORT), None, "{bad}");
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
    fn reasons() {
        let err = "bash: warning\n错误：端口 8443 已被占用，请修改 /etc/cloud-rvc.conf 中的 PORT\n";
        assert!(reason("", err).starts_with("端口 8443 已被占用"));
        let failed = "错误：启动失败，以上是最近的日志\n";
        let log = "Traceback\nOSError: 1\nRuntimeError: 2\n服务异常退出，3 秒后重启\n";
        assert_eq!(reason(log, failed), "RuntimeError: 2");
        assert_eq!(reason("正在启动\n", failed), "请查看 cloud-rvc logs");
        assert_eq!(reason("没有响应", ""), "没有响应");
        assert_eq!(reason("", ""), "命令执行失败");
    }

    #[test]
    fn stored_servers() {
        let old = r#"{"host":"1.2.3.4","port":8443,"key":"k","pin":"p"}"#;
        let server: Server = serde_json::from_str(old).unwrap();
        assert!(server.ssh.is_none() && server.address() == "1.2.3.4:8443");
        assert_eq!(serde_json::to_string(&server).unwrap(), old);
    }

    #[test]
    fn hex() {
        assert_eq!(from_hex(&to_hex(&[0, 171, 255])).unwrap(), [0, 171, 255]);
        assert!(from_hex("a").is_none() && from_hex("zz").is_none());
    }
}
