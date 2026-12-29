//! 测试工具：SSH 服务器。密码和命令交给测试进程应答，端口转发到本机。
//!
//! fake-ssh 端口 密钥种子 应答端口
use std::net::SocketAddr;
use std::sync::Arc;

use russh::keys::ssh_key::private::Ed25519Keypair;
use russh::server::{self, Auth, ChannelOpenHandle, Msg, Server as _, Session};
use russh::{Channel, ChannelId, ChannelOpenFailure, MethodKind};
use serde::Deserialize;
use tokio::io::{copy_bidirectional, AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

#[derive(Deserialize)]
struct Answer {
    code: u32,
    #[serde(default)]
    out: String,
    #[serde(default)]
    err: String,
}

#[derive(Clone)]
struct Fake {
    answers: u16,
}

impl Fake {
    async fn ask(&self, question: String) -> Answer {
        let mut test = TcpStream::connect(("127.0.0.1", self.answers))
            .await
            .unwrap();
        test.write_all(question.as_bytes()).await.unwrap();
        test.write_all(b"\n").await.unwrap();
        let mut answer = Vec::new();
        test.read_to_end(&mut answer).await.unwrap();
        serde_json::from_slice(&answer).unwrap()
    }
}

impl server::Server for Fake {
    type Handler = Self;
    fn new_client(&mut self, _: Option<SocketAddr>) -> Self {
        self.clone()
    }
}

impl server::Handler for Fake {
    type Error = russh::Error;

    async fn auth_password(&mut self, user: &str, password: &str) -> Result<Auth, Self::Error> {
        let question = format!("password {user} {password}");
        // 与 OpenSSH 相同：密码错误后仍可再试；2 表示不允许密码登录。
        let methods: &[MethodKind] = match self.ask(question).await.code {
            0 => return Ok(Auth::Accept),
            1 => &[MethodKind::PublicKey, MethodKind::Password],
            _ => &[MethodKind::PublicKey],
        };
        Ok(Auth::Reject {
            proceed_with_methods: Some(methods.into()),
            partial_success: false,
        })
    }

    async fn channel_open_session(
        &mut self,
        _: Channel<Msg>,
        reply: ChannelOpenHandle,
        _: &mut Session,
    ) -> Result<(), Self::Error> {
        reply.accept().await;
        Ok(())
    }

    async fn exec_request(
        &mut self,
        channel: ChannelId,
        command: &[u8],
        session: &mut Session,
    ) -> Result<(), Self::Error> {
        session.channel_success(channel)?;
        let (fake, client) = (self.clone(), session.handle());
        let question = format!("exec {}", String::from_utf8_lossy(command));
        tokio::spawn(async move {
            let answer = fake.ask(question).await;
            let _ = client.data(channel, answer.out).await;
            let _ = client.extended_data(channel, 1, answer.err).await;
            let _ = client.exit_status_request(channel, answer.code).await;
            let _ = client.close(channel).await;
        });
        Ok(())
    }

    async fn channel_open_direct_tcpip(
        &mut self,
        channel: Channel<Msg>,
        host: &str,
        port: u32,
        _: &str,
        _: u32,
        reply: ChannelOpenHandle,
        _: &mut Session,
    ) -> Result<(), Self::Error> {
        let host = host.to_string();
        tokio::spawn(async move {
            match TcpStream::connect((host, port as u16)).await {
                Ok(mut tcp) => {
                    reply.accept().await;
                    let _ = copy_bidirectional(&mut channel.into_stream(), &mut tcp).await;
                }
                Err(_) => reply.reject(ChannelOpenFailure::ConnectFailed).await,
            }
        });
        Ok(())
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() {
    let args: Vec<u16> = std::env::args()
        .skip(1)
        .map(|arg| arg.parse().expect("a number"))
        .collect();
    let [port, seed, answers] = args[..] else {
        panic!("usage: fake-ssh port seed answers")
    };
    let mut config = server::Config::default();
    config.auth_rejection_time = std::time::Duration::ZERO;
    config.keys = vec![Ed25519Keypair::from_seed(&[seed as u8; 32]).into()];
    let listener = TcpListener::bind(("127.0.0.1", port)).await.unwrap();
    println!("ready");
    Fake { answers }
        .run_on_socket(Arc::new(config), &listener)
        .await
        .unwrap();
}
