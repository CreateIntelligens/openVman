//! The recurrent mouth model: three causal convolution blocks, a GRU and a small head.

use std::fmt;

pub const INPUT: usize = 160;
pub const CONTROLS: usize = 6;
const HIDDEN: usize = 128;
const HEAD: usize = 64;
const KERNEL: usize = 3;
const DILATIONS: [usize; 3] = [1, 2, 4];
/// How many silent steps the running mean of the input starts from.
const PRIOR: f64 = 25.0;
/// Log-mel features stay within about 40 of each other; divided by this they are still far from overflowing.
const LEAST_DEVIATION: f32 = 1e-6;

const BLOCK_WEIGHTS: usize = HIDDEN * HIDDEN * KERNEL + HIDDEN + HIDDEN * HIDDEN + HIDDEN;
/// Number of 32-bit floats `Model::new` expects.
pub const WEIGHTS: usize = 2 * INPUT + 1
    + HIDDEN * INPUT + HIDDEN
    + DILATIONS.len() * BLOCK_WEIGHTS
    + 2 * 3 * HIDDEN * HIDDEN + 2 * 3 * HIDDEN
    + HEAD * HIDDEN + HEAD
    + CONTROLS * HEAD + CONTROLS;

#[derive(Debug, PartialEq, Eq)]
pub enum WeightsError {
    Length(usize),
    NotFinite,
    /// The input would be divided by next to nothing, which the network hides behind a frozen mouth.
    Deviation,
}

impl fmt::Display for WeightsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Length(n) => write!(f, "expected {WEIGHTS} weights, got {n}"),
            Self::NotFinite => write!(f, "weights hold a value that is not a finite number"),
            Self::Deviation => write!(f, "a standard deviation is below {LEAST_DEVIATION}"),
        }
    }
}

impl std::error::Error for WeightsError {}

/// Eight running sums, so that the compiler can use the CPU's vector instructions.
#[inline]
fn dot(a: &[f32], b: &[f32]) -> f32 {
    let mut sums = [0.0f32; 8];
    let ((left, a), (right, b)) = (a.as_chunks::<8>(), b.as_chunks::<8>());
    for (x, y) in left.iter().zip(right) {
        for i in 0..8 {
            sums[i] += x[i] * y[i];
        }
    }
    let rest: f32 = a.iter().zip(b).map(|(x, y)| x * y).sum();
    sums.iter().sum::<f32>() + rest
}

struct Dense {
    weights: Box<[f32]>,
    bias: Box<[f32]>,
}

impl Dense {
    #[inline]
    fn at(&self, row: usize, input: &[f32]) -> f32 {
        let n = input.len();
        self.bias[row] + dot(&self.weights[row * n..(row + 1) * n], input)
    }
}

struct Block {
    /// One matrix per tap, oldest first.
    taps: [Box<[f32]>; KERNEL],
    bias: Box<[f32]>,
    out: Dense,
    past: Box<[[f32; HIDDEN]]>,
    start: usize,
}

impl Block {
    fn run(&mut self, h: &mut [f32; HIDDEN]) {
        let len = self.past.len();
        let (oldest, middle) = (&self.past[self.start], &self.past[(self.start + len / 2) % len]);
        let mut mixed = [0.0; HIDDEN];
        for (o, value) in mixed.iter_mut().enumerate() {
            let row = o * HIDDEN..(o + 1) * HIDDEN;
            let sum = self.bias[o]
                + dot(&self.taps[0][row.clone()], oldest)
                + dot(&self.taps[1][row.clone()], middle)
                + dot(&self.taps[2][row], h);
            *value = sum.max(0.0);
        }
        self.past[self.start] = *h;
        self.start = (self.start + 1) % len;
        for (o, value) in h.iter_mut().enumerate() {
            *value += self.out.at(o, &mixed);
        }
    }
}

pub struct Model {
    mean: Box<[f32]>,
    deviation: Box<[f32]>,
    silence: f64,
    input: Dense,
    blocks: [Block; 3],
    gru_input: Dense,
    gru_state: Dense,
    head: Dense,
    last: Dense,
    sum: [f64; INPUT],
    count: f64,
    state: [f32; HIDDEN],
    output: [f32; CONTROLS],
}

struct Reader<'a>(&'a [f32]);

impl Reader<'_> {
    fn take(&mut self, n: usize) -> Box<[f32]> {
        let (now, later) = self.0.split_at(n);
        self.0 = later;
        now.into()
    }

    fn dense(&mut self, rows: usize, columns: usize) -> Dense {
        Dense { weights: self.take(rows * columns), bias: self.take(rows) }
    }

    fn block(&mut self, dilation: usize) -> Block {
        let packed = self.take(HIDDEN * HIDDEN * KERNEL);
        Block {
            taps: std::array::from_fn(|tap| packed.iter().skip(tap).step_by(KERNEL).copied().collect()),
            bias: self.take(HIDDEN),
            out: self.dense(HIDDEN, HIDDEN),
            past: vec![[0.0; HIDDEN]; 2 * dilation].into(),
            start: 0,
        }
    }
}

impl Model {
    pub fn new(weights: &[f32]) -> Result<Self, WeightsError> {
        if weights.len() != WEIGHTS {
            return Err(WeightsError::Length(weights.len()));
        }
        if !weights.iter().all(|w| w.is_finite()) {
            return Err(WeightsError::NotFinite);
        }
        if weights[INPUT..2 * INPUT].iter().any(|&d| d < LEAST_DEVIATION) {
            return Err(WeightsError::Deviation);
        }
        let mut from = Reader(weights);
        let (mean, deviation) = (from.take(INPUT), from.take(INPUT));
        let silence = f64::from(from.take(1)[0]);
        let input = from.dense(HIDDEN, INPUT);
        let blocks = DILATIONS.map(|dilation| from.block(dilation));
        let (of_input, of_state) = (from.take(3 * HIDDEN * HIDDEN), from.take(3 * HIDDEN * HIDDEN));
        let gru_input = Dense { weights: of_input, bias: from.take(3 * HIDDEN) };
        let gru_state = Dense { weights: of_state, bias: from.take(3 * HIDDEN) };
        let (head, last) = (from.dense(HEAD, HIDDEN), from.dense(CONTROLS, HEAD));
        let mut made = Self {
            mean, deviation, silence, input, blocks, gru_input, gru_state, head, last,
            sum: [0.0; INPUT], count: PRIOR, state: [0.0; HIDDEN], output: [0.0; CONTROLS],
        };
        made.reset();
        Ok(made)
    }

    pub fn reset(&mut self) {
        for (sum, mean) in self.sum.iter_mut().zip(&self.mean) {
            *sum = f64::from(*mean) * PRIOR;
        }
        self.count = PRIOR;
        self.state.fill(0.0);
        self.output.fill(0.0);
        for block in &mut self.blocks {
            block.past.iter_mut().for_each(|h| h.fill(0.0));
            block.start = 0;
        }
    }

    /// One 40 ms step from two 20 ms features. The controls belong to the sound three steps earlier.
    pub fn step(&mut self, input: &[f32; INPUT]) -> &[f32; CONTROLS] {
        let level = input.iter().map(|&v| f64::from(v)).sum::<f64>() / INPUT as f64;
        if level > self.silence {
            self.sum.iter_mut().zip(input).for_each(|(sum, &v)| *sum += f64::from(v));
            self.count += 1.0;
        }
        let x: [f32; INPUT] = std::array::from_fn(|i| {
            ((f64::from(input[i]) - self.sum[i] / self.count) / f64::from(self.deviation[i])) as f32
        });
        let mut h: [f32; HIDDEN] = std::array::from_fn(|o| self.input.at(o, &x));
        for block in &mut self.blocks {
            block.run(&mut h);
        }
        let sigmoid = |v: f32| 1.0 / (1.0 + (-v).exp());
        let next: [f32; HIDDEN] = std::array::from_fn(|o| {
            let gate = |k: usize| (self.gru_input.at(k * HIDDEN + o, &h), self.gru_state.at(k * HIDDEN + o, &self.state));
            let ((ri, rs), (zi, zs), (ni, ns)) = (gate(0), gate(1), gate(2));
            let (reset, keep) = (sigmoid(ri + rs), sigmoid(zi + zs));
            (1.0 - keep) * (ni + reset * ns).tanh() + keep * self.state[o]
        });
        self.state = next;
        let hidden: [f32; HEAD] = std::array::from_fn(|o| self.head.at(o, &self.state).max(0.0));
        self.output = std::array::from_fn(|o| self.last.at(o, &hidden));
        &self.output
    }
}
