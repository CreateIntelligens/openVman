use mouth_core::model::{Model, WeightsError, CONTROLS, INPUT, WEIGHTS};
use mouth_core::MouthStream;

fn random() -> impl FnMut() -> f32 {
    let mut state = 0x7172_abcd_u32;
    move || {
        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;
        state as f32 / 2147483648.0 - 1.0
    }
}

fn weights() -> Vec<f32> {
    let mut draw = random();
    let mut w: Vec<_> = (0..326_023).map(|_| draw() * 0.09).collect();
    for sigma in &mut w[160..320] {
        *sigma += 1.0;
    }
    w[320] = -0.25;
    w
}

#[test]
fn invalid_weights() {
    let mut w = weights();
    assert_eq!(w.len(), WEIGHTS);
    for len in [0, WEIGHTS - 1, WEIGHTS + 1] {
        assert_eq!(
            Model::new(&vec![0.; len]).err(),
            Some(WeightsError::Length(len))
        );
    }
    for value in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
        w[WEIGHTS - 1] = value;
        assert_eq!(Model::new(&w).err(), Some(WeightsError::NotFinite));
    }
    for value in [0., -1., 1e-39, f32::MIN_POSITIVE] {
        let mut w = weights();
        w[160] = value;
        assert_eq!(Model::new(&w).err(), Some(WeightsError::Deviation));
    }
}

fn linear(w: &[f64], b: &[f64], x: &[f64]) -> Vec<f64> {
    assert_eq!(w.len(), b.len() * x.len());
    let mut y = b.to_vec();
    for (row, out) in y.iter_mut().enumerate() {
        for (col, v) in x.iter().enumerate() {
            *out += w[row * x.len() + col] * v;
        }
    }
    y
}

fn dense(params: &mut &[f64], rows: usize, x: &[f64]) -> Vec<f64> {
    let (w, rest) = params.split_at(rows * x.len());
    let (bias, tail) = rest.split_at(rows);
    *params = tail;
    linear(w, bias, x)
}

fn sigmoid(x: f64) -> f64 {
    1.0 / (1.0 + (-x).exp())
}

// Keep the entire sequence so the oracle never needs a circular buffer or transposed taps.
fn reference(weights: &[f32], inputs: &[[f32; INPUT]]) -> Vec<Vec<f64>> {
    let params: Vec<_> = weights.iter().copied().map(f64::from).collect();
    let mut sums: Vec<_> = params[..160].iter().map(|v| v * 25.).collect();
    let mut count = 25.;
    let mut history = [Vec::new(), Vec::new(), Vec::new()];
    let mut state = vec![0.; 128];
    let mut outputs = Vec::new();
    for (t, frame) in inputs.iter().enumerate() {
        let mut x = frame.map(f64::from);
        if x.iter().sum::<f64>() / 160. > params[320] {
            count += 1.;
            for i in 0..160 {
                sums[i] += x[i];
            }
        }
        for i in 0..160 {
            x[i] = (x[i] - sums[i] / count) / params[160 + i];
        }

        let mut p = &params[321..];
        let mut h = dense(&mut p, 128, &x);
        for (past, d) in history.iter_mut().zip([1, 2, 4]) {
            past.push(h.clone());
            let mut taps = Vec::with_capacity(384);
            for (channel, _) in h.iter().enumerate() {
                for delay in [2 * d, d, 0] {
                    taps.push(if t >= delay {
                        past[t - delay][channel]
                    } else {
                        0.
                    });
                }
            }
            let mixed = dense(&mut p, 128, &taps);
            let relu: Vec<_> = mixed.into_iter().map(|v| v.max(0.)).collect();
            let residual = dense(&mut p, 128, &relu);
            for i in 0..128 {
                h[i] += residual[i];
            }
        }
        let (wi, rest) = p.split_at(384 * 128);
        let (wh, rest) = rest.split_at(384 * 128);
        let (bi, rest) = rest.split_at(384);
        let (bh, rest) = rest.split_at(384);
        p = rest;
        let a = linear(wi, bi, &h);
        let b = linear(wh, bh, &state);
        for i in 0..128 {
            let r = sigmoid(a[i] + b[i]);
            let z = sigmoid(a[128 + i] + b[128 + i]);
            let n = (a[256 + i] + r * b[256 + i]).tanh();
            state[i] = n + z * (state[i] - n);
        }
        let head = dense(&mut p, 64, &state);
        let relu: Vec<_> = head.into_iter().map(|v| v.max(0.)).collect();
        outputs.push(dense(&mut p, 6, &relu));
        assert!(p.is_empty());
    }
    outputs
}

#[test]
fn matches_f64_and_replays_after_reset() {
    let w = weights();
    let mut draw = random();
    let inputs: Vec<[f32; INPUT]> = (0..60)
        .map(|t| std::array::from_fn(|_| draw() + if t % 5 == 0 { -1. } else { 0.5 }))
        .collect();
    let expected = reference(&w, &inputs);
    let mut model = Model::new(&w).unwrap();
    let mut bits = Vec::new();
    for (t, input) in inputs.iter().enumerate() {
        let got = model.step(input);
        for (i, &value) in got.iter().enumerate() {
            let want = expected[t][i];
            assert!(
                (f64::from(value) - want).abs() <= 1e-3,
                "step {t}, control {i}: {value} vs {want}"
            );
        }
        bits.push(got.map(f32::to_bits));
    }
    assert!(bits.windows(2).any(|pair| pair[0] != pair[1]));
    model.reset();
    for (input, want) in inputs.iter().zip(bits) {
        assert_eq!(model.step(input).map(f32::to_bits), want);
    }
}

type Steps = Vec<[u32; CONTROLS]>;

fn feed(stream: &mut MouthStream, pcm: &[i16], steps: &mut Steps) {
    stream.append(pcm, |v| steps.push(v.map(f32::to_bits)));
}

#[test]
fn streams_are_independent_and_chunk_invariant() {
    let w = weights();
    let mut draw = random();
    let pcm: Vec<_> = (0..16000).map(|_| (draw() * 16000.) as i16).collect();
    let other: Vec<_> = pcm.iter().rev().copied().collect();
    let run = |samples: &[i16]| {
        let mut steps = Steps::new();
        feed(&mut MouthStream::new(&w).unwrap(), samples, &mut steps);
        steps
    };
    let expected = run(&pcm);
    let reversed = run(&other);
    assert_ne!(expected, reversed);
    assert_eq!(expected.len(), 25);
    let mut a = MouthStream::new(&w).unwrap();
    let mut b = MouthStream::new(&w).unwrap();
    for size in [1, 7, 320, 640, 1601, pcm.len()] {
        // Leave one unpaired feature pending before reset.
        a.append(&pcm[..320], |_| panic!());
        a.reset();
        b.reset();
        let (mut left, mut right) = (Steps::new(), Steps::new());
        let mut total = 0;
        for (x, y) in pcm.chunks(size).zip(other.chunks(size)) {
            feed(&mut a, x, &mut left);
            feed(&mut b, y, &mut right);
            total += x.len();
            // 320 warmup zeros put the first complete pair at sample 560.
            assert_eq!(left.len(), (total + 80) / 640);
        }
        assert_eq!(left, expected);
        assert_eq!(right, reversed);
    }
}
