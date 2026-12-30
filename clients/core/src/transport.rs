//! 与服务器之间的传输：优先使用 QUIC，UDP 不通时使用 WebSocket。
//!
//! QUIC 的声音使用数据报，丢包时不必等待重传；每个数据报附带前几包，用来补回丢失的声音。

use std::any::Any;
use std::collections::VecDeque;
use std::net::{Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::Arc;
use std::time::{Duration, Instant};

use futures_util::stream::{SplitSink, SplitStream};
use futures_util::{SinkExt, StreamExt};
use quinn::congestion::{Controller, ControllerFactory};
use quinn::crypto::rustls::QuicClientConfig;
use quinn::{ConnectionError, Endpoint, TransportConfig};
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::{Error as WsError, Message};
use tokio_tungstenite::{client_async_tls_with_config, Connector, MaybeTlsStream, WebSocketStream};

use crate::link::End;
use crate::protocol::{group, sequence, ungroup, ALPN, REPEAT};
use crate::server::{Duplex, NEW_CERTIFICATE, RELOGIN};
use crate::{tls, Error, Server};

/// WebSocket 先连上时，再等待 QUIC 的时间。
const GRACE: Duration = Duration::from_millis(800);
const IDLE: Duration = Duration::from_secs(10);
const WINDOW: u64 = 128 * 1024;

type Socket = WebSocketStream<MaybeTlsStream<Box<dyn Duplex>>>;

pub(crate) enum Incoming {
    Text(String),
    Audio(Vec<u8>),
    /// 服务器给出的关闭码。
    Closed(Option<u16>),
}

pub(crate) enum Sender {
    WebSocket(SplitSink<Socket, Message>),
    Quic {
        connection: quinn::Connection,
        control: quinn::SendStream,
        recent: VecDeque<Vec<u8>>,
    },
}

pub(crate) enum Receiver {
    WebSocket(SplitStream<Socket>),
    Quic {
        connection: quinn::Connection,
        control: quinn::RecvStream,
        line: Vec<u8>,
        ready: VecDeque<Incoming>,
        next: u32,
        /// 没有补回的包数。
        lost: u64,
    },
}

/// 连接已断开。
pub(crate) struct Gone;

impl Sender {
    /// 建立 QUIC 连接后需要在第一条消息中验证登录信息。
    pub fn quic(&self) -> bool {
        matches!(self, Self::Quic { .. })
    }

    pub async fn text(&mut self, text: String) -> Result<(), Gone> {
        match self {
            Self::WebSocket(sink) => sink.send(Message::text(text)).await.map_err(|_| Gone),
            Self::Quic { control, .. } => control
                .write_all(format!("{text}\n").as_bytes())
                .await
                .map_err(|_| Gone),
        }
    }

    pub async fn audio(&mut self, packet: Vec<u8>) -> Result<(), Gone> {
        match self {
            Self::WebSocket(sink) => sink.send(Message::binary(packet)).await.map_err(|_| Gone),
            Self::Quic {
                connection, recent, ..
            } => {
                recent.push_back(packet);
                if recent.len() > 1 + REPEAT {
                    recent.pop_front();
                }
                let limit = connection.max_datagram_size().ok_or(Gone)?;
                connection
                    .send_datagram(group(&*recent, limit).into())
                    .map_err(|_| Gone)
            }
        }
    }

    /// 通知服务器正常结束。
    pub async fn close(&mut self) {
        match self {
            Self::WebSocket(sink) => drop(sink.close().await),
            Self::Quic { connection, .. } => connection.close(0u32.into(), b""),
        }
    }
}

impl Receiver {
    /// 没有补回的包数，仅用于 QUIC。
    pub fn lost(&self) -> u64 {
        match self {
            Self::WebSocket(_) => 0,
            Self::Quic { lost, .. } => *lost,
        }
    }

    /// 可以随时取消，不会丢失消息。
    pub async fn next(&mut self) -> Incoming {
        let (connection, control, line, ready, next, lost) = match self {
            Self::WebSocket(stream) => loop {
                return match stream.next().await {
                    Some(Ok(Message::Text(text))) => Incoming::Text(text.to_string()),
                    Some(Ok(Message::Binary(data))) => Incoming::Audio(data.to_vec()),
                    Some(Ok(Message::Close(frame))) => {
                        Incoming::Closed(frame.map(|f| u16::from(f.code)))
                    }
                    Some(Ok(_)) => continue,
                    None | Some(Err(_)) => Incoming::Closed(None),
                };
            },
            Self::Quic {
                connection,
                control,
                line,
                ready,
                next,
                lost,
            } => (connection, control, line, ready, next, lost),
        };
        loop {
            if let Some(message) = ready.pop_front() {
                return message;
            }
            tokio::select! {
                data = connection.read_datagram() => {
                    let Ok(data) = data else { break };
                    for packet in ungroup(&data) {
                        let seq = sequence(packet);
                        if seq >= *next {
                            *lost += u64::from(seq - *next);
                            *next = seq.wrapping_add(1);
                            ready.push_back(Incoming::Audio(packet.to_vec()));
                        }
                    }
                }
                chunk = control.read_chunk(64 * 1024, true) => {
                    let Ok(Some(chunk)) = chunk else { break };
                    line.extend_from_slice(&chunk.bytes);
                    while let Some(end) = line.iter().position(|&b| b == b'\n') {
                        let rest = line.split_off(end + 1);
                        let text = std::mem::replace(line, rest);
                        ready.push_back(Incoming::Text(String::from_utf8_lossy(&text).into()));
                    }
                }
            }
        }
        Incoming::Closed(match connection.closed().await {
            ConnectionError::ApplicationClosed(reason) => {
                u16::try_from(reason.error_code.into_inner()).ok()
            }
            _ => None,
        })
    }
}

/// 连接服务器。`udp` 表示可以使用 QUIC；经 SSH 连接时只能使用 TCP。
pub(crate) async fn open(server: &Server, udp: bool) -> Result<(Sender, Receiver), End> {
    if !udp || server.ssh.is_some() {
        return websocket(server).await;
    }
    let quic = async {
        match quic(server).await {
            Some(link) => link,
            None => std::future::pending().await,
        }
    };
    tokio::pin!(quic);
    tokio::select! {
        link = &mut quic => Ok(link),
        other = websocket(server) => match other {
            Ok(other) => Ok(timeout(GRACE, quic).await.unwrap_or(other)),
            Err(end) => Err(end),
        },
    }
}

async fn websocket(server: &Server) -> Result<(Sender, Receiver), End> {
    let stream = server.reach(false).await?;
    let mut request = format!("wss://{}:{}/v1/stream", server.host, server.port)
        .into_client_request()
        .map_err(|_| End::Fatal("服务器地址不正确"))?;
    let bearer = format!("Bearer {}", server.key)
        .parse()
        .map_err(|_| Error::stale(RELOGIN))?;
    request.headers_mut().insert("Authorization", bearer);
    let (config, seen) = tls::config(Some(&server.pin));
    let tls = Connector::Rustls(Arc::new(config));
    let (socket, _) = client_async_tls_with_config(request, stream, None, Some(tls))
        .await
        .map_err(|e| match e {
            _ if seen.mismatch() => Error::stale(NEW_CERTIFICATE).into(),
            WsError::Http(r) if r.status() == 401 => Error::stale(RELOGIN).into(),
            WsError::Http(r) if r.status() == 404 => End::Fatal("服务端版本不兼容，请更新"),
            WsError::Http(r) => format!("服务器返回 {}", r.status().as_u16()).into(),
            _ => "连接已断开".into(),
        })?;
    let (sink, stream) = socket.split();
    Ok((Sender::WebSocket(sink), Receiver::WebSocket(stream)))
}

/// 不通时返回 None，原因由 WebSocket 连接给出。
async fn quic(server: &Server) -> Option<(Sender, Receiver)> {
    let host = server.host.trim_matches(['[', ']']);
    let to = tokio::net::lookup_host((host, server.port))
        .await
        .ok()?
        .next()?;
    let from: SocketAddr = match to {
        SocketAddr::V4(_) => (Ipv4Addr::UNSPECIFIED, 0).into(),
        SocketAddr::V6(_) => (Ipv6Addr::UNSPECIFIED, 0).into(),
    };
    let (mut tls, _) = tls::config(Some(&server.pin));
    tls.alpn_protocols = vec![ALPN.into()];
    let mut config = quinn::ClientConfig::new(Arc::new(QuicClientConfig::try_from(tls).ok()?));
    let mut transport = TransportConfig::default();
    transport
        .max_idle_timeout(Some(IDLE.try_into().ok()?))
        .congestion_controller_factory(Arc::new(FixedWindow));
    config.transport_config(Arc::new(transport));
    let endpoint = Endpoint::client(from).ok()?;
    let connection = endpoint
        .connect_with(config, to, host) // 代理软件可能按此名称改写目标，必须是实际地址
        .ok()?
        .await
        .ok()?;
    connection.max_datagram_size()?;
    let (send, receive) = connection.open_bi().await.ok()?;
    Some((
        Sender::Quic {
            connection: connection.clone(),
            control: send,
            recent: VecDeque::new(),
        },
        Receiver::Quic {
            connection,
            control: receive,
            line: Vec::new(),
            ready: VecDeque::new(),
            next: 0,
            lost: 0,
        },
    ))
}

/// 固定的发送窗口。声音的码率低而稳定，丢包时减速只会增加延迟。
#[derive(Clone, Debug)]
struct FixedWindow;

impl ControllerFactory for FixedWindow {
    fn build(self: Arc<Self>, _: Instant, _: u16) -> Box<dyn Controller> {
        Box::new(FixedWindow)
    }
}

impl Controller for FixedWindow {
    fn on_congestion_event(&mut self, _: Instant, _: Instant, _: bool, _: u64) {}
    fn on_mtu_update(&mut self, _: u16) {}
    fn window(&self) -> u64 {
        WINDOW
    }
    fn clone_box(&self) -> Box<dyn Controller> {
        Box::new(self.clone())
    }
    fn initial_window(&self) -> u64 {
        WINDOW
    }
    fn into_any(self: Box<Self>) -> Box<dyn Any> {
        self
    }
}
