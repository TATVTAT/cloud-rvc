//! 通知和托盘的英文。程序内部始终使用中文，显示时才转换，规则与 app.js 的 `t` 相同。

use std::cmp::Reverse;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::LazyLock;

static ENGLISH: AtomicBool = AtomicBool::new(false);

static WORDS: LazyLock<BTreeMap<String, String>> = LazyLock::new(|| {
    let file = include_str!("../../ui/en.js");
    let (_, words) = file.split_once("ENGLISH = ").expect("en.js");
    serde_json::from_str(words.trim_end().trim_end_matches(';')).expect("en.js")
});

/// 有可变部分的条目，长的在前。
static PATTERNS: LazyLock<Vec<(&str, &str)>> = LazyLock::new(|| {
    let mut found: Vec<_> = WORDS
        .iter()
        .filter(|(from, _)| from.contains("{}"))
        .map(|(from, to)| (from.as_str(), to.as_str()))
        .collect();
    found.sort_by_key(|(from, _)| Reverse(from.chars().count()));
    found
});

pub fn use_english(english: bool) {
    ENGLISH.store(english, Relaxed);
}

pub fn english() -> bool {
    ENGLISH.load(Relaxed)
}

/// 按语言返回 `text`，没有对应的英文时返回原文。
pub fn tr(text: &str) -> String {
    if english() {
        translate(text)
    } else {
        text.into()
    }
}

fn translate(text: &str) -> String {
    if let Some(word) = WORDS.get(text) {
        return word.clone();
    }
    if let Some(done) = PATTERNS.iter().find_map(|(from, to)| fill(from, to, text)) {
        return done;
    }
    // 由逗号连接的几句，逐句转换
    let Some((first, rest)) = text.split_once('，') else {
        return text.into();
    };
    let (one, mut two) = (translate(first), translate(rest));
    if one == first && two == rest {
        return text.into();
    }
    if two != rest && two.as_bytes().get(1).is_some_and(u8::is_ascii_lowercase) {
        two[..1].make_ascii_lowercase();
    }
    format!("{one}, {two}")
}

/// `text` 符合 `from` 时，把可变部分填入 `to`。
fn fill(from: &str, to: &str, text: &str) -> Option<String> {
    let (first, others) = from.split_once("{}")?;
    let mut rest = text.strip_prefix(first)?;
    let mut others = others.split("{}").peekable();
    let (first, mut to) = to.split_once("{}")?;
    let mut line = first.to_string();
    while let Some(next) = others.next() {
        let at = match others.peek() {
            Some(_) => rest.find(next)?,
            None => rest.strip_suffix(next)?.len(),
        };
        line.push_str(&translate(&rest[..at]));
        rest = &rest[at + next.len()..];
        let (part, after) = to.split_once("{}").unwrap_or((to, ""));
        line.push_str(part);
        to = after;
    }
    Some(line)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn translates() {
        for (text, expected) in [
            ("正在变声", "Converting"),
            ("正在变声：少女音", "Converting: 少女音"),
            ("已静音，连接超时", "Muted, connection timed out"),
            (
                "服务器返回 500，重试中",
                "The server returned 500, retrying",
            ),
            (
                "2 个客户端正在使用，麦克风：静音",
                "2 clients connected, mic: muted",
            ),
            (
                "通知无法显示：已被系统拦截",
                "The notification cannot be shown: Blocked by the system",
            ),
            (
                "端口 8443 已被占用，请修改 /etc/cloud-rvc.conf 中的 PORT",
                "Port 8443 is in use, change PORT in /etc/cloud-rvc.conf",
            ),
            (
                "index_rate 必须在 0 到 1 之间",
                "index_rate must be between 0 and 1",
            ),
            ("你好，世界", "你好，世界"),
            ("RuntimeError: out of memory", "RuntimeError: out of memory"),
            ("", ""),
        ] {
            assert_eq!(translate(text), expected);
        }
        assert_eq!(tr("正在变声"), "正在变声");
    }
}
