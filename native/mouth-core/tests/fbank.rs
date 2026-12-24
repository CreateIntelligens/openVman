use mouth_core::fbank::{Fbank, MEL_BINS};

fn fixture() -> (Vec<i16>, Vec<f32>) {
    let data = include_bytes!("fixtures/fbank.bin");
    let samples = u32::from_le_bytes(data[..4].try_into().unwrap()) as usize;
    let frames = u32::from_le_bytes(data[4..8].try_into().unwrap()) as usize;
    assert_eq!((samples, frames), (16000, 50));
    let (pcm, mel) = data[8..].split_at(samples * 2);
    assert_eq!(mel.len(), frames * MEL_BINS * 4);
    (
        pcm.as_chunks::<2>()
            .0
            .iter()
            .map(|v| i16::from_le_bytes(*v))
            .collect(),
        mel.as_chunks::<4>()
            .0
            .iter()
            .map(|v| f32::from_le_bytes(*v))
            .collect(),
    )
}

fn extract(bank: &mut Fbank, pcm: &[i16], size: usize) -> Vec<u32> {
    let mut bits = Vec::new();
    for chunk in pcm.chunks(size) {
        bank.append(chunk, |frame| bits.extend(frame.map(f32::to_bits)));
    }
    bits
}

#[test]
fn matches_streaming_js() {
    let (pcm, expected) = fixture();
    let actual = extract(&mut Fbank::new(), &pcm, pcm.len());
    assert_eq!(actual.len(), expected.len());
    for (i, (bits, want)) in actual.into_iter().zip(expected).enumerate() {
        let got = f32::from_bits(bits);
        assert!(
            (got - want).abs() <= 1e-5,
            "frame {}, bin {}: {got} vs {want}",
            i / MEL_BINS,
            i % MEL_BINS
        );
    }
}

#[test]
fn chunking_and_reset_preserve_bits() {
    let pcm = fixture().0;
    let expected = extract(&mut Fbank::new(), &pcm, pcm.len());
    let mut bank = Fbank::new();
    for size in [1, 7, 320, 640, 1601, pcm.len()] {
        assert_eq!(extract(&mut bank, &pcm, size), expected, "size {size}");
        bank.reset();
    }
}

#[test]
fn repeated_trims_preserve_bits() {
    let pcm = fixture().0.repeat(11);
    assert_eq!(
        extract(&mut Fbank::new(), &pcm, 97),
        extract(&mut Fbank::new(), &pcm, pcm.len())
    );
}
