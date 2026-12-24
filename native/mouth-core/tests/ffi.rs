use std::ptr::{null, null_mut};

use mouth_core::ffi::*;
use mouth_core::model::{CONTROLS, WEIGHTS};
use mouth_core::MouthStream;

fn weights() -> Vec<f32> {
    let mut w: Vec<_> = (0..WEIGHTS)
        .map(|i| ((i * 37 % 101) as f32 - 50.) * 0.001)
        .collect();
    w[160..320].fill(4.);
    w
}

#[test]
fn invalid_arguments_and_empty_input() {
    assert_eq!(mouth_weights_len(), WEIGHTS);
    let mut w = weights();
    let pcm = [1; 1280];
    let mut out = [99.; 2 * CONTROLS];
    unsafe {
        mouth_destroy(null_mut());
        mouth_reset(null_mut());
        assert!(mouth_create(null(), WEIGHTS).is_null());
        assert!(mouth_create(w.as_ptr(), WEIGHTS - 1).is_null());
        let stream = mouth_create(w.as_ptr(), WEIGHTS);
        assert!(!stream.is_null());
        assert_eq!(
            mouth_append(null_mut(), pcm.as_ptr(), pcm.len(), out.as_mut_ptr(), 2),
            0
        );
        assert_eq!(
            mouth_append(stream, null(), pcm.len(), out.as_mut_ptr(), 2),
            0
        );
        assert_eq!(
            mouth_append(stream, pcm.as_ptr(), 0, out.as_mut_ptr(), 2),
            0
        );
        assert_eq!(out, [99.; 2 * CONTROLS]);
        assert_eq!(
            mouth_append(stream, pcm.as_ptr(), pcm.len(), null_mut(), 0),
            2
        );
        mouth_destroy(stream);
        w[0] = f32::NAN;
        assert!(mouth_create(w.as_ptr(), WEIGHTS).is_null());
    }
}

#[test]
fn reports_all_steps_and_writes_only_room() {
    let w = weights();
    let pcm: Vec<_> = (0..2560).map(|i| (i * 137) as i16).collect();
    let mut expected = Vec::new();
    MouthStream::new(&w)
        .unwrap()
        .append(&pcm, |v| expected.extend(v.map(f32::to_bits)));
    assert_eq!(expected.len(), 4 * CONTROLS);
    assert_ne!(expected[..CONTROLS], expected[3 * CONTROLS..]);
    const GUARD: f32 = 123456.;
    unsafe {
        let stream = mouth_create(w.as_ptr(), WEIGHTS);
        assert!(!stream.is_null());
        for room in [0, 1, 3, 4] {
            mouth_reset(stream);
            let mut out = [GUARD; 4 * CONTROLS + 2];
            let count = mouth_append(stream, pcm.as_ptr(), 1920, out.as_mut_ptr().add(1), room);
            assert_eq!(count, 3);
            let written = room.min(3) * CONTROLS;
            assert_eq!(out[0], GUARD);
            assert_eq!(
                out[1..1 + written]
                    .iter()
                    .copied()
                    .map(f32::to_bits)
                    .collect::<Vec<_>>(),
                expected[..written]
            );
            assert!(out[1 + written..].iter().all(|&v| v == GUARD));
            // Dropped steps still advance the recurrent state.
            let mut last = [GUARD; CONTROLS];
            assert_eq!(
                mouth_append(stream, pcm[1920..].as_ptr(), 640, last.as_mut_ptr(), 1),
                1
            );
            assert_eq!(last.map(f32::to_bits), expected[3 * CONTROLS..]);
        }
        mouth_destroy(stream);
    }
}
