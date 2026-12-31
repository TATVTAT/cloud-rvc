//! 经 SSH 连接服务器：登录、执行 cloud-rvc 命令、转发服务端口。

use std::future::Future;
use std::sync::{Arc, Mutex, OnceLock, Weak};
use std::time::Duration;

use russh::client::{connect_stream, AuthResult, Config, Handle, Handler, Msg};
use russh::keys::{HashAlg, PublicKeyOrCertificate};
use russh::{Channel, ChannelMsg, ChannelOpenFailure, MethodKind};
use serde::{Deserialize, Serialize};
use tokio::io::{copy, duplex, split, DuplexStream};
use tokio::runtime::{Builder, Handle as Runtime};
use tokio::time::{sleep, timeout};

use crate::server::{connect, last_line, Error, Field};

const COMMAND: &str = "/usr/local/bin/cloud-rvc";
const HANDSHAKE: Duration = Duration::from_secs(15);
/// 启动服务最多需要一分多钟，期间没有输出。
const COMMAND_WAIT: Duration = Duration::from_secs(90);
/// 会话闲置后保留的时间，长于界面查询状态的间隔。
const LINGER: Duration = Duration::from_secs(30);
const LOST: &str = "SSH 连接已断开";

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Ssh {
    pub host: String,
    pub port: u16,
    #[serde(default = "root")]
    pub user: String,
    pub password: String,
    /// 服务器公钥的 SHA-256，首次登录时记录。
    pub fingerprint: String,
}

fn root() -> String {
    "root".into()
}

type Session = Handle<Check>;
type Slot = tokio::sync::Mutex<Weak<Session>>;

/// 最近使用的服务器，对它的请求共用一条会话，闲置后断开。
static RECENT: Mutex<Option<(Ssh, Arc<Slot>)>> = Mutex::new(None);

struct Check {
    /// 为空时接受任意公钥。
    expected: String,
    seen: Arc<Mutex<String>>,
}

impl Handler for Check {
    type Error = russh::Error;

    async fn check_server_key(
        &mut self,
        key: &PublicKeyOrCertificate,
    ) -> Result<bool, Self::Error> {
        let PublicKeyOrCertificate::PublicKey { key, .. } = key else {
            return Ok(false);
        };
        let fingerprint = key.fingerprint(HashAlg::Sha256).to_string();
        let accepted = self.expected.is_empty() || self.expected == fingerprint;
        *self.seen.lock().unwrap() = fingerprint;
        Ok(accepted)
    }
}

/// 会话由独立线程维护，供各次调用共用。
async fn kept<T: Send + 'static>(
    work: impl Future<Output = Result<T, Error>> + Send + 'static,
) -> Result<T, Error> {
    static KEEPER: OnceLock<Runtime> = OnceLock::new();
    let keeper = KEEPER.get_or_init(|| {
        let runtime = Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("cannot start the SSH runtime");
        let handle = runtime.handle().clone();
        std::thread::spawn(move || runtime.block_on(std::future::pending::<()>()));
        handle
    });
    let done = keeper.spawn(work).await;
    done.unwrap_or_else(|_| Err("程序内部错误".into()))
}

/// 打开通道，`port` 为 None 时用于执行命令。会话已断开时返回 None。
async fn channel(session: &Session, port: Option<u16>) -> Option<Result<Channel<Msg>, Error>> {
    let opened = async {
        match port {
            Some(port) => {
                session
                    .channel_open_direct_tcpip("127.0.0.1", port.into(), "127.0.0.1", 0)
                    .await
            }
            None => session.channel_open_session().await,
        }
    };
    match timeout(Duration::from_secs(5), opened).await {
        Ok(Ok(channel)) => Some(Ok(channel)),
        Ok(Err(russh::Error::ChannelOpenFailure(reason))) => Some(Err(match reason {
            ChannelOpenFailure::AdministrativelyProhibited => "服务器未开启 SSH 端口转发".into(),
            _ => Error {
                stale: true,
                ..Error::from("服务没有响应")
            },
        })),
        _ => None,
    }
}

impl Ssh {
    /// 登录并记录服务器指纹。
    pub async fn login(mut self) -> Result<Self, Error> {
        kept(async move {
            let (session, fingerprint) = self.connect().await?;
            self.fingerprint = fingerprint;
            let session = Arc::new(session);
            *self.slot().lock().await = Arc::downgrade(&session);
            linger(session);
            Ok(self)
        })
        .await
    }

    async fn connect(&self) -> Result<(Session, String), Error> {
        let refused = Error::at(Field::Port, "连接被拒绝，请检查端口和服务器");
        let silent = "连接超时，请检查服务器是否开机".into();
        let tcp = connect(&self.host, self.port, refused, silent).await?;
        let seen = Arc::new(Mutex::default());
        let check = Check {
            expected: self.fingerprint.clone(),
            seen: seen.clone(),
        };
        let mut config = Config::default();
        config.keepalive_interval = Some(Duration::from_secs(10));
        // 重新协商密钥会造成断音，避免在使用中途进行。
        config.limits.rekey_time_limit = Duration::from_secs(24 * 3600);
        let shaken = timeout(HANDSHAKE, connect_stream(Arc::new(config), tcp, check)).await;
        let mut session = match shaken {
            Ok(Ok(session)) => session,
            Ok(Err(russh::Error::UnknownKey)) => {
                return Err(Error {
                    changed: true,
                    ..Error::from("服务器身份已变更")
                })
            }
            _ => return Err(Error::at(Field::Port, "SSH 连接失败，请检查端口和服务器")),
        };
        let answer = timeout(
            HANDSHAKE,
            session.authenticate_password(&self.user, &self.password),
        )
        .await;
        match answer {
            Ok(Ok(AuthResult::Success)) => {
                let fingerprint = seen.lock().unwrap().clone();
                Ok((session, fingerprint))
            }
            // 连接中断时没有可用的登录方式，不能当作密码错误。
            Ok(Ok(AuthResult::Failure {
                remaining_methods, ..
            })) if !remaining_methods.is_empty() => {
                if remaining_methods.contains(&MethodKind::Password) {
                    Err(Error::at(Field::Password, "用户名或 SSH 密码错误"))
                } else {
                    Err(Error::relogin("服务器不支持 SSH 密码登录"))
                }
            }
            _ => Err(LOST.into()),
        }
    }

    /// 用已保存的登录信息连接。
    async fn reconnect(&self) -> Result<Arc<Session>, Error> {
        let reason = match self.connect().await {
            Ok((session, _)) => return Ok(Arc::new(session)),
            Err(e) if e.field == Field::Password => "SSH 密码已更改，请重新登录",
            Err(e) if e.changed => "服务器身份已变更，请重新登录",
            Err(e) => return Err(e),
        };
        Err(Error::relogin(reason))
    }

    fn slot(&self) -> Arc<Slot> {
        let mut recent = RECENT.lock().unwrap();
        match &*recent {
            Some((ssh, slot)) if ssh == self => slot.clone(),
            _ => {
                let slot = Arc::<Slot>::default();
                *recent = Some((self.clone(), slot.clone()));
                slot
            }
        }
    }

    /// 在共用的会话上打开通道，会话已断开时重新连接。
    async fn shared(&self, port: Option<u16>) -> Result<Channel<Msg>, Error> {
        let slot = self.slot();
        let mut recent = slot.lock().await;
        if let Some(session) = std::mem::take(&mut *recent).upgrade() {
            if let Some(channel) = channel(&session, port).await {
                *recent = Arc::downgrade(&session);
                linger(session);
                return channel;
            }
        }
        let session = self.reconnect().await?;
        *recent = Arc::downgrade(&session);
        let channel = channel(&session, port).await;
        linger(session);
        channel.unwrap_or_else(|| Err(LOST.into()))
    }

    /// 执行 cloud-rvc 命令，返回退出码、标准输出和错误输出。
    pub async fn run(&self, action: &'static str) -> Result<(u32, String, String), Error> {
        let ssh = self.clone();
        kept(async move {
            let mut channel = ssh.shared(None).await?;
            // 命令的输出固定为中文，显示时再转换
            let command = format!("env LANGUAGE=zh {COMMAND} {action}");
            channel.exec(true, command).await.map_err(|_| LOST)?;
            let (mut code, mut out, mut err) = (None, Vec::new(), Vec::new());
            let mut limit = COMMAND_WAIT;
            while let Ok(Some(message)) = timeout(limit, channel.wait()).await {
                match message {
                    ChannelMsg::Data { data } => out.extend_from_slice(&data),
                    ChannelMsg::ExtendedData { data, .. } => err.extend_from_slice(&data),
                    ChannelMsg::ExitStatus { exit_status } => {
                        code = Some(exit_status);
                        limit = Duration::from_secs(2);
                    }
                    _ => {}
                }
            }
            let text = |bytes: Vec<u8>| String::from_utf8_lossy(&bytes).into_owned();
            let (code, out, err) = (code.ok_or(LOST)?, text(out), text(err));
            // 非 root 用户经 sudo 执行。sudo 的警告不影响执行，被拒绝时才没有命令的输出。
            let sudo = last_line(&err).is_some_and(|line| line.contains("sudo"));
            if code != 0 && sudo && !out.contains("cloud-rvc") {
                return Err(Error::at(Field::User, "没有权限，请使用 root"));
            }
            Ok((code, out, err))
        })
        .await
    }

    /// 连接服务器本机的端口。`shared` 为 false 时单独使用一条会话。
    pub async fn dial(&self, port: u16, shared: bool) -> Result<DuplexStream, Error> {
        let ssh = self.clone();
        kept(async move {
            let (session, channel) = if shared {
                (None, ssh.shared(Some(port)).await?)
            } else {
                let session = ssh.reconnect().await?;
                let channel = channel(&session, Some(port)).await;
                (Some(session), channel.unwrap_or_else(|| Err(LOST.into()))?)
            };
            let (ours, theirs) = duplex(64 * 1024);
            tokio::spawn(async move {
                let _session = session;
                let (mut from_server, mut to_server) = split(channel.into_stream());
                let (mut from_us, mut to_us) = split(theirs);
                tokio::select! {
                    _ = copy(&mut from_server, &mut to_us) => {}
                    _ = copy(&mut from_us, &mut to_server) => {}
                }
            });
            Ok(ours)
        })
        .await
    }
}

fn linger(session: Arc<Session>) {
    tokio::spawn(async move {
        sleep(LINGER).await;
        drop(session);
    });
}
