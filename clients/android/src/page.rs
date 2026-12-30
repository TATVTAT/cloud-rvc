//! 接收页面中选择的文件。
//!
//! 页面把文件发到本机端口，内容直接转发给服务器，手机上不另存一份。
//! 端口只在上传期间开放，地址中的随机编号防止其他应用使用。

use std::io::{Error, ErrorKind, Result};
use std::net::{Ipv4Addr, TcpListener};
use std::pin::Pin;
use std::sync::Arc;
use std::task::{ready, Context, Poll};
use std::time::Duration;

use cloud_rvc_core::{random_id, Upload};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt, ReadBuf};
use tokio::net::TcpStream;
use tokio::time::timeout;

const WAIT: Duration = Duration::from_secs(15);
const ACCEPTED: &[u8] = b"HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
const PREFLIGHT: &[u8] = b"HTTP/1.1 204 No Content\r\nAccess-Control-Allow-Origin: *\r\nAccess-Control-Allow-Headers: *\r\nAccess-Control-Allow-Private-Network: true\r\nConnection: close\r\n\r\n";

/// 返回接收地址和等待上传的文件。页面依次把第 n 个文件发到“地址/n”。
pub fn receive(names: Vec<String>) -> Result<(String, Vec<Upload>)> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    let (port, id) = (listener.local_addr()?.port(), random_id());
    let listener = Arc::new(listener);
    let files = names.into_iter().enumerate().map(|(n, name)| {
        let (listener, path) = (listener.clone(), format!("/{id}/{n}"));
        let open = move || Box::pin(async move { accept(&listener, &path).await }) as _;
        Upload {
            name,
            open: Box::new(open),
        }
    });
    Ok((format!("http://127.0.0.1:{port}/{id}"), files.collect()))
}

async fn accept(
    listener: &TcpListener,
    path: &str,
) -> Result<(u64, Box<dyn AsyncRead + Send + Unpin>)> {
    let listener = listener.try_clone()?;
    listener.set_nonblocking(true)?;
    let listener = tokio::net::TcpListener::from_std(listener)?;
    let find = async {
        loop {
            let (stream, _) = listener.accept().await?;
            let read = timeout(Duration::from_secs(2), Body::read(stream, path)).await;
            if let Ok(Ok(Some(body))) = read {
                return Ok((body.left, Box::new(body) as _));
            }
        }
    };
    timeout(WAIT, find)
        .await
        .unwrap_or_else(|_| Err(Error::new(ErrorKind::TimedOut, "页面没有响应")))
}

struct Body {
    stream: TcpStream,
    /// 与请求头一起收到的内容。
    early: Vec<u8>,
    left: u64,
}

impl Body {
    /// 读取请求头，不是发给 `path` 的文件时返回 None。
    async fn read(mut stream: TcpStream, path: &str) -> Result<Option<Self>> {
        let mut head = Vec::new();
        let end = loop {
            if let Some(at) = head.windows(4).position(|w| w == b"\r\n\r\n") {
                break at;
            }
            if head.len() > 16 * 1024 || stream.read_buf(&mut head).await? == 0 {
                return Ok(None);
            }
        };
        let early = head.split_off(end + 4);
        let head = String::from_utf8_lossy(&head).into_owned();
        let mut lines = head.lines();
        let mut first = lines.next().unwrap_or("").split(' ');
        let (method, target) = (first.next(), first.next());
        if target != Some(path) {
            return Ok(None);
        }
        if method == Some("OPTIONS") {
            stream.write_all(PREFLIGHT).await?;
            stream.shutdown().await?;
            return Ok(None);
        }
        let length = lines
            .filter_map(|line| line.split_once(':'))
            .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
            .and_then(|(_, value)| value.trim().parse().ok());
        Ok(length.filter(|_| method == Some("POST")).map(|left| Self {
            stream,
            early,
            left,
        }))
    }
}

impl AsyncRead for Body {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<Result<()>> {
        let body = self.get_mut();
        let room = out.remaining().min(body.left as usize);
        if room == 0 {
            return Poll::Ready(Ok(()));
        }
        if !body.early.is_empty() {
            let part: Vec<u8> = body.early.drain(..room.min(body.early.len())).collect();
            out.put_slice(&part);
            body.left -= part.len() as u64;
        } else {
            let mut chunk = [0; 16 * 1024];
            let mut part = ReadBuf::new(&mut chunk[..room.min(16 * 1024)]);
            ready!(Pin::new(&mut body.stream).poll_read(cx, &mut part))?;
            if part.filled().is_empty() {
                return Poll::Ready(Err(Error::new(ErrorKind::UnexpectedEof, "页面已关闭")));
            }
            out.put_slice(part.filled());
            body.left -= part.filled().len() as u64;
        }
        if body.left == 0 {
            let _ = body.stream.try_write(ACCEPTED);
        }
        Poll::Ready(Ok(()))
    }
}
