use std::collections::VecDeque;

use crate::RATE;

const START_MARGIN: usize = RATE * 60 / 1000;
const MAX_MARGIN: usize = RATE * 400 / 1000;

struct Chunk {
    pcm: Vec<i16>,
    ts: u64,
}

/// 播放缓冲：把成块到达的音频变成连续输出，不足时补静音。
pub struct Playout {
    chunks: VecDeque<Chunk>,
    size: usize,
    offset: usize,
    wait: usize,
    margin: usize,
    playing: bool,
    pub underruns: u32,
    /// 当前播放音频的采集位置，静音时为 None。
    pub position: Option<u64>,
}

impl Default for Playout {
    fn default() -> Self {
        Self {
            chunks: VecDeque::new(),
            size: 0,
            offset: 0,
            wait: 0,
            margin: START_MARGIN,
            playing: false,
            underruns: 0,
            position: None,
        }
    }
}

impl Playout {
    /// `burst`：服务器一次返回的采样数。
    pub fn push(&mut self, pcm: Vec<i16>, ts: u64, burst: usize) {
        if !self.playing && self.chunks.is_empty() {
            self.wait = self.margin;
        }
        self.size += pcm.len();
        self.chunks.push_back(Chunk { pcm, ts });
        // 网络恢复后积压的音频会一次到达，丢弃最旧的，避免延迟一直偏高。
        if self.size > 2 * burst + self.margin + RATE / 10 {
            while self.size - self.chunks[0].pcm.len() >= burst + self.margin {
                self.size -= self.chunks[0].pcm.len() - self.offset;
                self.offset = 0;
                self.chunks.pop_front();
            }
        }
    }

    /// 填满 `out`，不足部分为静音。
    pub fn pull(&mut self, out: &mut [i16]) {
        out.fill(0);
        let mut done = 0;
        if !self.playing {
            if self.chunks.is_empty() {
                self.position = None;
                return;
            }
            done = out.len().min(self.wait);
            self.wait -= done;
            if self.wait > 0 {
                return;
            }
            self.playing = true;
        }
        while done < out.len() {
            let Some(chunk) = self.chunks.front() else {
                break;
            };
            let take = (out.len() - done).min(chunk.pcm.len() - self.offset);
            out[done..done + take].copy_from_slice(&chunk.pcm[self.offset..self.offset + take]);
            done += take;
            self.offset += take;
            self.size -= take;
            self.position = Some(chunk.ts + self.offset as u64);
            if self.offset == chunk.pcm.len() {
                self.chunks.pop_front();
                self.offset = 0;
            }
        }
        if done < out.len() {
            self.playing = false;
            self.underruns += 1;
            self.margin = MAX_MARGIN.min(self.margin + RATE / 50);
        }
    }

    pub fn clear(&mut self) {
        self.chunks.clear();
        (self.size, self.offset, self.wait) = (0, 0, 0);
        self.playing = false;
        self.position = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::FRAME;

    fn pull(p: &mut Playout, n: usize) -> Vec<i16> {
        let mut out = vec![9; n];
        p.pull(&mut out);
        out
    }

    #[test]
    fn silence_without_audio() {
        let mut p = Playout::default();
        assert_eq!(pull(&mut p, 500), vec![0; 500]);
        assert_eq!((p.underruns, p.position), (0, None));
    }

    #[test]
    fn waits_plays_in_order_then_goes_silent() {
        let mut p = Playout::default();
        for i in 0..5u64 {
            let at = i * FRAME as u64;
            p.push(
                (0..FRAME).map(|k| (at as usize + k + 1) as i16).collect(),
                at,
                5 * FRAME,
            );
        }
        // 声卡的读取长度与包长不一致。
        let got: Vec<i16> = (0..30).flat_map(|_| pull(&mut p, 441)).collect();
        assert!(got[..START_MARGIN].iter().all(|&x| x == 0));
        let voice = &got[START_MARGIN..START_MARGIN + 5 * FRAME];
        assert!(voice.iter().enumerate().all(|(i, &x)| x == (i + 1) as i16));
        assert!(got[START_MARGIN + 5 * FRAME..].iter().all(|&x| x == 0));
        assert!(p.underruns == 1 && p.margin > START_MARGIN);
    }

    #[test]
    fn a_stall_does_not_add_lasting_delay() {
        let (mut p, burst) = (Playout::default(), 5 * FRAME);
        pull(&mut p, 10);
        for i in 0..100u64 {
            p.push(vec![1; FRAME], i * FRAME as u64, burst);
        }
        assert!(p.size <= 2 * burst + p.margin + RATE / 10);
        assert_eq!(
            p.size,
            p.chunks.iter().map(|c| c.pcm.len()).sum::<usize>() - p.offset
        );
        p.clear();
        assert_eq!(pull(&mut p, 100), vec![0; 100]);
    }
}
