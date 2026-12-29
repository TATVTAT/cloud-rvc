//! 通信格式，见 docs/protocol.md。

pub const VERSION: u64 = 1;
pub const RATE: usize = 48_000;
/// 每包采样数：20 ms，单声道。
pub const FRAME: usize = 960;
pub const HEADER: usize = 14;

const KIND_AUDIO: u8 = 1;
const FLAG_MUTED: u8 = 1;

pub fn pack(seq: u32, ts: u64, payload: &[u8]) -> Vec<u8> {
    let mut m = Vec::with_capacity(HEADER + payload.len());
    m.extend_from_slice(&[KIND_AUDIO, 0]);
    m.extend_from_slice(&seq.to_be_bytes());
    m.extend_from_slice(&ts.to_be_bytes());
    m.extend_from_slice(payload);
    m
}

pub struct Audio<'a> {
    pub muted: bool,
    pub ts: u64,
    pub payload: &'a [u8],
}

pub fn unpack(m: &[u8]) -> Option<Audio<'_>> {
    if m.len() <= HEADER || m[0] != KIND_AUDIO {
        return None;
    }
    Some(Audio {
        muted: m[1] & FLAG_MUTED != 0,
        ts: u64::from_be_bytes(m[6..14].try_into().unwrap()),
        payload: &m[HEADER..],
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn audio_round_trip() {
        let m = pack(7, 0x0102_0304_0506, b"abc");
        assert_eq!(&m[..HEADER], [1, 0, 0, 0, 0, 7, 0, 0, 1, 2, 3, 4, 5, 6]);
        let a = unpack(&m).unwrap();
        assert!(!a.muted && a.ts == 0x0102_0304_0506 && a.payload == b"abc");
        assert!(unpack(&m[..HEADER]).is_none() && unpack(&[2; 40]).is_none());
    }
}
