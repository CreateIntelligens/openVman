//! Streaming log-mel features. The same contract as `streaming-fbank.mjs`: 80 bins, 50 ms window, 20 ms hop.

use std::f64::consts::PI;

pub const SAMPLE_RATE: usize = 16_000;
pub const MEL_BINS: usize = 80;
const FRAME: usize = 800;
const HOP: usize = 320;
const FFT: usize = 1024;
const HALF: usize = FFT / 2;
const FLOOR: f64 = 1.0 / 8_388_608.0; // 2^-23
const WARMUP: usize = 320;
/// Samples a frame reads before its own hop position.
const LOOKBACK: usize = FRAME / 2 - HOP / 2;
const TRIM: usize = 1600;
/// The most the buffer ever holds, so that a phone's audio thread never waits for memory.
const CAPACITY: usize = TRIM + FRAME + 2 * HOP;

fn mel(frequency: f64) -> f64 {
    1127.0 * (frequency / 700.0).ln_1p()
}

struct Filter {
    first: usize,
    weights: Vec<f64>,
}

pub struct Fbank {
    window: [f64; FRAME],
    cos: [f64; HALF],
    sin: [f64; HALF],
    filters: Vec<Filter>,
    real: [f64; FFT],
    imaginary: [f64; FFT],
    buffer: Vec<f32>,
    /// Absolute sample index of `buffer[0]`. 64 bits: 32 run out after a day and a half.
    start: u64,
    frames: u64,
}

impl Default for Fbank {
    fn default() -> Self {
        Self::new()
    }
}

impl Fbank {
    pub fn new() -> Self {
        let angle = |i: usize| -2.0 * PI * i as f64 / FFT as f64;
        let (low, high) = (mel(20.0), mel(SAMPLE_RATE as f64 / 2.0));
        let step = (high - low) / (MEL_BINS + 1) as f64;
        let filters = (0..MEL_BINS)
            .map(|bin| {
                let left = low + bin as f64 * step;
                let center = low + (bin + 1) as f64 * step;
                let right = low + (bin + 2) as f64 * step;
                let weight = |i: usize| {
                    let at = mel(i as f64 * SAMPLE_RATE as f64 / FFT as f64);
                    ((at - left) / (center - left)).min((right - at) / (right - center))
                };
                let first = (0..HALF).find(|&i| weight(i) > 0.0).unwrap_or(0);
                Filter { first, weights: (first..HALF).map(weight).take_while(|w| *w > 0.0).collect() }
            })
            .collect();
        let mut made = Self {
            window: std::array::from_fn(|i| {
                (0.5 - 0.5 * (2.0 * PI * i as f64 / (FRAME - 1) as f64).cos()).powf(0.85)
            }),
            cos: std::array::from_fn(|i| angle(i).cos()),
            sin: std::array::from_fn(|i| angle(i).sin()),
            filters,
            real: [0.0; FFT],
            imaginary: [0.0; FFT],
            buffer: Vec::with_capacity(CAPACITY),
            start: 0,
            frames: 0,
        };
        made.reset();
        made
    }

    pub fn reset(&mut self) {
        self.buffer.clear();
        self.buffer.resize(WARMUP, 0.0);
        self.start = 0;
        self.frames = 0;
    }

    /// Calls `out` once for every 20 ms frame the new samples complete.
    pub fn append(&mut self, pcm: &[i16], mut out: impl FnMut(&[f32; MEL_BINS])) {
        for part in pcm.chunks(HOP) {
            self.buffer.extend(part.iter().map(|&s| (f64::from(s) / 32767.0) as f32));
            while self.start + self.buffer.len() as u64 >= self.hop() + (FRAME / 2 + HOP / 2) as u64 {
                let feature = self.frame();
                self.frames += 1;
                out(&feature);
            }
            let unread = self.hop().saturating_sub(LOOKBACK as u64);
            if unread >= self.start + TRIM as u64 {
                self.buffer.drain(..(unread - self.start) as usize);
                self.start = unread;
            }
        }
    }

    fn hop(&self) -> u64 {
        self.frames * HOP as u64
    }

    fn frame(&mut self) -> [f32; MEL_BINS] {
        let from = self.hop() as i64 - LOOKBACK as i64;
        self.real.fill(0.0);
        self.imaginary.fill(0.0);
        for i in 0..FRAME {
            let at = from + i as i64;
            // The first frame reaches back before the sound: mirror it there.
            let at = if at < 0 { -at - 1 } else { at } as u64;
            self.real[i] = f64::from(self.buffer[(at - self.start) as usize]);
        }
        let mean = self.real[..FRAME].iter().sum::<f64>() / FRAME as f64;
        self.real[..FRAME].iter_mut().for_each(|v| *v -= mean);
        for i in (1..FRAME).rev() {
            self.real[i] = (self.real[i] - 0.97 * self.real[i - 1]) * self.window[i];
        }
        self.real[0] *= 0.03 * self.window[0];
        self.fft();
        std::array::from_fn(|bin| {
            let Filter { first, weights } = &self.filters[bin];
            let energy: f64 = weights
                .iter()
                .enumerate()
                .map(|(i, w)| w * (self.real[first + i].powi(2) + self.imaginary[first + i].powi(2)))
                .sum();
            energy.max(FLOOR).ln() as f32
        })
    }

    fn fft(&mut self) {
        let (re, im) = (&mut self.real, &mut self.imaginary);
        for i in 1..FFT {
            let j = i.reverse_bits() >> (usize::BITS - FFT.trailing_zeros());
            if i < j {
                re.swap(i, j);
                im.swap(i, j);
            }
        }
        let mut size = 2;
        while size <= FFT {
            let (half, stride) = (size / 2, FFT / size);
            for offset in (0..FFT).step_by(size) {
                for i in 0..half {
                    let (even, odd) = (offset + i, offset + i + half);
                    let (c, s) = (self.cos[i * stride], self.sin[i * stride]);
                    let (r, m) = (re[odd] * c - im[odd] * s, re[odd] * s + im[odd] * c);
                    re[odd] = re[even] - r;
                    im[odd] = im[even] - m;
                    re[even] += r;
                    im[even] += m;
                }
            }
            size *= 2;
        }
    }
}
