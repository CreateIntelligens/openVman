//! The C interface, for Swift, Kotlin (JNI) and WebAssembly. Declared in `include/mouth_core.h`.
//!
//! A stream belongs to one thread at a time.

use crate::model::{CONTROLS, WEIGHTS};
use crate::MouthStream;

/// Number of 32-bit floats `mouth_create` expects.
#[no_mangle]
pub extern "C" fn mouth_weights_len() -> usize {
    WEIGHTS
}

/// Returns null when the weights do not fit this version of the model.
///
/// # Safety
/// `weights` must point to `len` readable floats, or be null.
#[no_mangle]
pub unsafe extern "C" fn mouth_create(weights: *const f32, len: usize) -> *mut MouthStream {
    if weights.is_null() || len != WEIGHTS {
        return std::ptr::null_mut();
    }
    match MouthStream::new(std::slice::from_raw_parts(weights, len)) {
        Ok(stream) => Box::into_raw(Box::new(stream)),
        Err(_) => std::ptr::null_mut(),
    }
}

/// # Safety
/// `stream` must come from `mouth_create` and not be used afterwards. Null is ignored.
#[no_mangle]
pub unsafe extern "C" fn mouth_destroy(stream: *mut MouthStream) {
    if !stream.is_null() {
        drop(Box::from_raw(stream));
    }
}

/// Call before every new utterance.
///
/// # Safety
/// `stream` must come from `mouth_create`. Null is ignored.
#[no_mangle]
pub unsafe extern "C" fn mouth_reset(stream: *mut MouthStream) {
    if let Some(stream) = stream.as_mut() {
        stream.reset();
    }
}

/// Feeds 16 kHz mono samples and writes six floats for every 40 ms step they complete. Returns the number of steps,
/// which may exceed `room_steps`: the steps past it are lost, so allow `samples / 640 + 1`. Allocates nothing.
///
/// # Safety
/// `stream` must come from `mouth_create`, `pcm` must hold `samples` values and `out` room for
/// `room_steps * 6` floats. Both must be aligned for their type and must not overlap.
#[no_mangle]
pub unsafe extern "C" fn mouth_append(
    stream: *mut MouthStream, pcm: *const i16, samples: usize, out: *mut f32, room_steps: usize,
) -> usize {
    let Some(stream) = stream.as_mut() else { return 0 };
    if pcm.is_null() || samples == 0 {
        return 0;
    }
    let mut steps = 0;
    stream.append(std::slice::from_raw_parts(pcm, samples), |controls| {
        if steps < room_steps && !out.is_null() {
            std::ptr::copy_nonoverlapping(controls.as_ptr(), out.add(steps * CONTROLS), CONTROLS);
        }
        steps += 1;
    });
    steps
}
