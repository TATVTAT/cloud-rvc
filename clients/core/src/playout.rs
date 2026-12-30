use std::collections::VecDeque;

use crate::{FRAME, RATE};

const fn ms(n: usize) -> i64 {
    (RATE * n / 1000) as i64
}

/// 在观察到的最晚到达时间之外多留的余量。
const SPARE: i64 = ms(40);
/// 余量的范围，从正常到达的时间算起。
const LEAST: i64 = ms(60);
const MOST: i64 = ms(400);
/// 到达时间保留多久，再次断音后延长。
const WATCH: i64 = ms(60_000);
const LONGEST_WATCH: i64 = ms(240_000);
/// 相隔不到这么久的断音视为同一次卡顿。
const HICCUP: i64 = ms(10_000);
/// 声音持续偏晚这么久，说明采集中断过或网络变慢，不是短暂停顿。
const BEHIND: i64 = ms(500);

struct Chunk {
    pcm: Vec<i16>,
    ts: i64,
    /// 丢包后补出的声音。
    concealed: bool,
}

fn peak(pcm: &[i16]) -> i32 {
    pcm.iter().map(|&s| (s as i32).abs()).max().unwrap_or(0)
}

/// 播放缓冲：把成块到达的音频变成连续输出，不足时补静音。
///
/// 按实际的到达时间调整余量：断音后立即加大，网络平稳时在说话间隙中减小。
/// TCP 丢包时，后面的声音要等重传，通常晚一个往返以上，因此开始时按往返时间预留。
pub struct Playout {
    chunks: VecDeque<Chunk>,
    offset: usize,
    playing: bool,
    /// 正在播放时，下一段声音应有的位置。
    next: i64,
    /// 已输出的采样数。
    clock: i64,
    /// 每秒内最早和最晚的到达时间：[秒, 最早, 最晚]。
    arrivals: VecDeque<[i64; 3]>,
    burst: i64,
    watch: i64,
    /// 上次断音的时间。
    dropped: Option<i64>,
    /// 每一块都有声音晚于允许的最大值：[开始时间, 最近一次]。
    behind: Option<[i64; 2]>,
    /// 预计的停顿时间，按它预留余量到 `expires` 为止。
    stall: Option<i64>,
    expires: i64,
    loudest: i32,
    pub underruns: u32,
    /// 当前播放音频的采集位置，静音时为 None。
    pub position: Option<u64>,
}

impl Default for Playout {
    fn default() -> Self {
        Self {
            chunks: VecDeque::new(),
            offset: 0,
            playing: false,
            next: 0,
            clock: 0,
            arrivals: VecDeque::new(),
            burst: 0,
            watch: WATCH,
            dropped: None,
            behind: None,
            stall: None,
            expires: 0,
            loudest: 0,
            underruns: 0,
            position: None,
        }
    }
}

impl Playout {
    /// 使用 TCP 时的网络往返时间，用来估计丢包后的停顿。多次测量取最短的。
    pub fn set_rtt(&mut self, rtt_ms: u32) {
        let stall = ms(rtt_ms.min(1000) as usize * 3 / 2).clamp(LEAST, MOST);
        self.stall = Some(self.stall.map_or(stall, |known| known.min(stall)));
    }

    /// `burst`：服务器一次返回的采样数。
    pub fn push(&mut self, pcm: Vec<i16>, ts: u64, burst: usize) {
        let ts = ts as i64;
        let late = self.clock - ts;
        // 声卡暂停过，之前的记录不再适用
        if self.arrivals.iter().any(|a| late < a[1] - MOST) {
            self.arrivals.clear();
        }
        if !self.arrivals.is_empty() && late + SPARE > self.target().1 {
            let since = match self.behind {
                Some([since, last]) if self.clock - last <= burst as i64 + ms(100) => since,
                _ => self.clock,
            };
            self.behind = Some([since, self.clock]);
            if self.clock - since >= BEHIND {
                self.arrivals.clear();
                self.behind = None;
            }
        }
        if self.arrivals.is_empty() {
            self.expires = self.clock + self.watch;
        }
        self.burst = burst as i64;
        let second = self.clock / RATE as i64;
        match self.arrivals.back_mut() {
            Some(a) if a[0] == second => *a = [second, a[1].min(late), a[2].max(late)],
            _ => self.arrivals.push_back([second, late, late]),
        }
        while (second - self.arrivals[0][0]) * RATE as i64 > self.watch {
            self.arrivals.pop_front();
        }
        self.add(pcm, ts, false);
    }

    /// 加入补出的声音。不影响余量，也不会从这里开始播放。
    pub fn conceal(&mut self, pcm: Vec<i16>, ts: u64) {
        self.add(pcm, ts as i64, true);
    }

    fn add(&mut self, pcm: Vec<i16>, ts: i64, concealed: bool) {
        self.chunks.push_back(Chunk { pcm, ts, concealed });
        if self.chunks.len() * FRAME > 5 * RATE {
            self.chunks.pop_front();
            self.offset = 0;
        }
    }

    /// 从采集到播放应间隔的时间，以及允许的最大值。
    fn target(&self) -> (i64, i64) {
        let first = self.arrivals.iter().map(|a| a[1]).min().unwrap_or(0);
        let last = self.arrivals.iter().map(|a| a[2]).max().unwrap_or(0);
        // 一块中的第一帧等待最久
        let usual = first + (self.burst - FRAME as i64).max(0);
        let expected = self.stall.filter(|_| self.clock < self.expires);
        let most = usual + MOST;
        (
            (last + SPARE)
                .max(usual + expected.unwrap_or(LEAST))
                .min(most),
            most,
        )
    }

    /// 填满 `out`，不足部分为静音。
    pub fn pull(&mut self, out: &mut [i16]) {
        out.fill(0);
        self.fill(out);
        self.clock += out.len() as i64;
    }

    fn fill(&mut self, out: &mut [i16]) {
        let (target, most) = self.target();
        // 网络恢复后积压的声音会一次到达，丢弃过旧的，避免延迟一直偏高
        if self.age(0).is_some_and(|age| age > most) {
            let keep = |p: &Self, age| age <= target || (p.chunks.len() == 1 && age <= most);
            while self.age(0).is_some_and(|age| !keep(self, age)) {
                self.chunks.pop_front();
                self.offset = 0;
            }
            if let Some(chunk) = self.chunks.front() {
                self.next = chunk.ts;
            }
        }
        let mut done = 0;
        if !self.playing {
            while self.chunks.front().is_some_and(|c| c.concealed) {
                self.chunks.pop_front();
            }
            let Some(age) = self.age(0) else {
                self.position = None;
                return;
            };
            done = (target - age).max(0) as usize;
            if done >= out.len() {
                return;
            }
            self.playing = true;
            self.next = self.chunks[0].ts;
        }
        while done < out.len() {
            // 中间缺少声音时静音，到后面的声音应播放的时间再继续
            if self.offset == 0 && self.chunks.front().is_some_and(|c| c.ts > self.next) {
                break;
            }
            if self.offset == 0
                && self
                    .age(done)
                    .is_some_and(|age| age >= target + FRAME as i64)
            {
                self.shorten();
            }
            let Some(chunk) = self.chunks.front() else {
                break;
            };
            let take = (out.len() - done).min(chunk.pcm.len() - self.offset);
            out[done..done + take].copy_from_slice(&chunk.pcm[self.offset..self.offset + take]);
            done += take;
            self.offset += take;
            self.next = chunk.ts + self.offset as i64;
            self.position = Some(self.next as u64);
            if self.offset == chunk.pcm.len() {
                self.loudest = peak(&chunk.pcm).max(self.loudest - self.loudest / 256);
                self.chunks.pop_front();
                self.offset = 0;
            }
        }
        if done < out.len() {
            self.playing = false;
            self.underruns += 1;
            if !self.chunks.is_empty() {
                return;
            }
            if self.dropped.is_none_or(|at| self.clock - at > HICCUP) {
                self.watch = (self.watch * 2).min(LONGEST_WATCH);
            }
            self.dropped = Some(self.clock);
        }
    }

    /// 队首的声音在 `done` 个采样之后播放时，距采集的时间。
    fn age(&self, done: usize) -> Option<i64> {
        let chunk = self.chunks.front()?;
        Some(self.clock + done as i64 - chunk.ts - self.offset as i64)
    }

    /// 把两帧安静的声音叠成一帧，延迟减少 20 ms。
    fn shorten(&mut self) {
        let (Some(a), Some(b)) = (self.chunks.front(), self.chunks.get(1)) else {
            return;
        };
        let quiet = |c: &Chunk| peak(&c.pcm) * 16 <= self.loudest;
        let joined = a.ts + a.pcm.len() as i64 == b.ts && a.pcm.len() == b.pcm.len();
        if !joined || !quiet(a) || !quiet(b) {
            return;
        }
        let n = a.pcm.len() as i32;
        let mix = |(i, (&x, &y)): (usize, (&i16, &i16))| {
            ((x as i32 * (n - i as i32) + y as i32 * i as i32) / n) as i16
        };
        let pcm = a.pcm.iter().zip(&b.pcm).enumerate().map(mix).collect();
        self.chunks.pop_front();
        self.chunks[0].pcm = pcm;
        self.next = self.chunks[0].ts;
    }

    pub fn clear(&mut self) {
        self.chunks.clear();
        self.arrivals.clear();
        self.behind = None;
        self.stall = None;
        self.offset = 0;
        self.playing = false;
        self.position = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const BURST: usize = 5 * FRAME;

    fn pull(p: &mut Playout, n: usize) -> Vec<i16> {
        let mut out = vec![9; n];
        p.pull(&mut out);
        out
    }

    /// 播放若干块。`late` 为第 n 块晚到的毫秒数，`level` 为这一块的音量。返回最后的延迟，毫秒。
    fn play(
        p: &mut Playout,
        blocks: std::ops::Range<u64>,
        late: impl Fn(u64) -> usize,
        level: impl Fn(u64) -> i16,
    ) -> i64 {
        let mut waiting: VecDeque<(u64, i64)> = VecDeque::new();
        let mut arrive = 0;
        let receive = |p: &mut Playout, waiting: &mut VecDeque<(u64, i64)>| {
            while waiting.front().is_some_and(|w| w.1 <= p.clock) {
                let n = waiting.pop_front().unwrap().0;
                for i in 0..5 {
                    let ts = n * BURST as u64 + i * FRAME as u64;
                    p.push(vec![level(n); FRAME], ts, BURST);
                }
            }
        };
        for n in blocks {
            // 后面的声音不会先到
            arrive = arrive.max((n + 1) as i64 * BURST as i64 + ms(late(n)));
            waiting.push_back((n, arrive));
            for _ in 0..5 {
                receive(p, &mut waiting);
                pull(p, FRAME);
            }
        }
        receive(p, &mut waiting);
        (p.clock - p.position.unwrap() as i64) * 1000 / RATE as i64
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
            let pcm = (0..FRAME).map(|k| (at as usize + k + 1) as i16).collect();
            p.push(pcm, at, BURST);
        }
        // 声卡的读取长度与包长不一致。
        let got: Vec<i16> = (0..30).flat_map(|_| pull(&mut p, 441)).collect();
        let wait = LEAST as usize;
        assert!(got[..wait].iter().all(|&x| x == 0));
        let voice = &got[wait..wait + BURST];
        assert!(voice.iter().enumerate().all(|(i, &x)| x == (i + 1) as i16));
        assert!(got[wait + BURST..].iter().all(|&x| x == 0));
        assert_eq!(p.underruns, 1);
    }

    #[test]
    fn a_lost_packet_after_the_start_is_not_heard() {
        let mut p = Playout::default();
        p.set_rtt(175);
        play(&mut p, 0..100, |n| if n == 5 { 200 } else { 0 }, |_| 9000);
        assert_eq!(p.underruns, 0);
    }

    #[test]
    fn missing_audio_keeps_the_delay() {
        let mut p = Playout::default();
        let voice =
            |p: &mut Playout, n: u64| p.push(vec![n as i16; FRAME], n * FRAME as u64, FRAME);
        let mut heard = Vec::new();
        for n in 0..40 {
            match n {
                // 补出的声音照常播放，其余部分静音
                10 => p.conceal(vec![100; FRAME], n * FRAME as u64),
                20..25 => {}
                _ => voice(&mut p, n),
            }
            heard.push(pull(&mut p, FRAME)[0]);
        }
        let wait = heard.iter().position(|&x| x > 0).unwrap() as u64 - 1;
        let expected = |at: u64| match at.checked_sub(wait) {
            Some(10) => 100,
            None | Some(20..25) => 0,
            Some(n) => n as i16,
        };
        assert_eq!(heard, (0..40).map(expected).collect::<Vec<_>>());
        assert_eq!(p.underruns, 1);
    }

    #[test]
    fn a_microphone_restart_does_not_cause_dropouts() {
        // 麦克风中断后，采集位置从此落后于播放时间
        fn run(p: &mut Playout, burst: u64, frames: std::ops::Range<u64>) -> u32 {
            for n in frames {
                if n % burst == burst - 1 {
                    for k in n + 1 - burst..=n {
                        p.push(vec![9; FRAME], k * FRAME as u64, burst as usize * FRAME);
                    }
                }
                pull(p, FRAME);
            }
            p.underruns
        }
        for burst in [5, 13, 50] {
            for gap in (5..=150).step_by(10) {
                let mut p = Playout::default();
                run(&mut p, burst, 0..10 * burst);
                for _ in 0..gap {
                    pull(&mut p, FRAME);
                }
                let start = 10 * burst;
                let recovered = run(&mut p, burst, start..start + 200);
                let after = run(&mut p, burst, start + 200..start + 800);
                assert_eq!(after, recovered, "burst {burst} gap {gap}");
                assert!(recovered <= 6, "burst {burst} gap {gap}: {recovered}");
            }
        }
    }

    #[test]
    fn delay_shrinks_in_pauses_on_a_steady_network() {
        let mut p = Playout::default();
        p.set_rtt(175);
        let begin = play(&mut p, 0..50, |_| 0, |_| 9000);
        // 一直在说话时不改动声音
        let talking = play(&mut p, 50..700, |_| 0, |_| 9000);
        let pause = |n| if n % 20 < 4 { 10 } else { 9000 };
        let steady = play(&mut p, 700..800, |_| 0, pause);
        assert_eq!((begin, talking), (362, 362));
        assert!((160..200).contains(&steady), "{steady}");
        assert_eq!(p.underruns, 0);
    }

    #[test]
    fn a_dropout_raises_the_delay_for_longer() {
        let mut p = Playout::default();
        let pause = |n| if n % 20 < 4 { 10 } else { 9000 };
        let late = |n| if n % 800 == 799 { 250 } else { 0 };
        play(&mut p, 0..3200, late, pause);
        assert_eq!(p.underruns, 1);
    }

    #[test]
    fn one_hiccup_raises_the_delay_only_for_a_while() {
        let mut p = Playout::default();
        let pause = |n| if n % 20 < 4 { 10 } else { 9000 };
        let begin = play(&mut p, 0..100, |_| 0, pause);
        // 几秒内连续卡顿四次
        let late = |n| match n {
            110 | 130 | 150 | 170 => 300 + 10 * (n as usize - 110),
            _ => 0,
        };
        let raised = play(&mut p, 100..600, late, pause);
        assert!(raised > begin + 200, "{begin} {raised}");
        let after = play(&mut p, 600..1600, |_| 0, pause);
        assert!(after <= begin + 20, "{begin} {after}");
    }

    #[test]
    fn an_outage_does_not_add_lasting_delay() {
        let mut p = Playout::default();
        let late = |n| if n == 20 { 3000 } else { 0 };
        let after = play(&mut p, 0..100, late, |_| 9000);
        assert!(after <= 520, "{after}");
        assert!(p.chunks.len() < 40);
        p.clear();
        assert_eq!(pull(&mut p, 100), vec![0; 100]);
    }

    #[test]
    fn a_paused_sound_card_does_not_add_lasting_delay() {
        let mut p = Playout::default();
        play(&mut p, 0..50, |_| 0, |_| 9000);
        for i in 250..400 {
            p.push(vec![9000; FRAME], i * FRAME as u64, BURST);
        }
        pull(&mut p, FRAME);
        assert!(p.chunks.len() < 30, "{}", p.chunks.len());
    }
}
