//! 通信格式，见 docs/protocol.md。

pub const VERSION: u64 = 1;
pub const RATE: usize = 48_000;
/// 每包采样数：20 ms，单声道。
pub const FRAME: usize = 960;
pub const HEADER: usize = 14;
pub const ALPN: &str = "cloud-rvc";
/// QUIC 的每个数据报附带之前的包数。
pub const REPEAT: usize = 2;
/// 服务器经 QUIC 返回一块声音时，相邻两包的间隔（采样数），5 ms。
pub const SPACING: usize = 240;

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

pub fn sequence(m: &[u8]) -> u32 {
    u32::from_be_bytes(m[2..6].try_into().unwrap())
}

/// 合并连续的几包，从旧到新。超出长度时舍弃较旧的。
pub fn group<'a>(
    packets: impl IntoIterator<Item = &'a Vec<u8>, IntoIter: DoubleEndedIterator>,
    limit: usize,
) -> Vec<u8> {
    let (mut chosen, mut size) = (Vec::new(), 0);
    for packet in packets.into_iter().rev() {
        size += 2 + packet.len();
        if !chosen.is_empty() && size > limit {
            break;
        }
        chosen.push(packet);
    }
    let mut data = Vec::with_capacity(size);
    for packet in chosen.into_iter().rev() {
        data.extend_from_slice(&(packet.len() as u16).to_be_bytes());
        data.extend_from_slice(packet);
    }
    data
}

pub fn ungroup(mut data: &[u8]) -> Vec<&[u8]> {
    let mut packets = Vec::new();
    while let Some((size, rest)) = data.split_first_chunk() {
        let size = u16::from_be_bytes(*size) as usize;
        if size <= HEADER || size > rest.len() {
            break;
        }
        let (packet, left) = rest.split_at(size);
        packets.push(packet);
        data = left;
    }
    packets
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn group_round_trip() {
        let packets: Vec<_> = (0..3)
            .map(|i| pack(i, 960 * i as u64, &[i as u8; 200]))
            .collect();
        let all = group(&packets, 1200);
        assert_eq!(ungroup(&all), packets);
        assert_eq!(ungroup(&group(&packets, 500)), packets[1..]);
        assert_eq!(ungroup(&group(&packets, 10)), packets[2..]);
        assert_eq!(ungroup(&all[..all.len() - 1]), packets[..2]);
        assert_eq!(sequence(&packets[2]), 2);
    }

    #[test]
    fn audio_round_trip() {
        let m = pack(7, 0x0102_0304_0506, b"abc");
        assert_eq!(&m[..HEADER], [1, 0, 0, 0, 0, 7, 0, 0, 1, 2, 3, 4, 5, 6]);
        let a = unpack(&m).unwrap();
        assert!(!a.muted && a.ts == 0x0102_0304_0506 && a.payload == b"abc");
        assert!(unpack(&m[..HEADER]).is_none() && unpack(&[2; 40]).is_none());
    }
}
