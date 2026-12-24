//! Turns 16 kHz speech into the six mouth controls of the v2 avatar engine.
//!
//! The weights are not part of this repository: callers hand them over. See README.md.

pub mod fbank;
pub mod ffi;
pub mod model;

use fbank::{Fbank, MEL_BINS};
use model::{Model, WeightsError, CONTROLS, INPUT};

/// Sound in, controls out. One per voice; `reset` between utterances.
pub struct MouthStream {
    fbank: Fbank,
    model: Model,
    pair: [f32; INPUT],
    /// Whether the first half of `pair` already holds a 20 ms feature.
    half: bool,
}

impl MouthStream {
    pub fn new(weights: &[f32]) -> Result<Self, WeightsError> {
        Ok(Self { fbank: Fbank::new(), model: Model::new(weights)?, pair: [0.0; INPUT], half: false })
    }

    pub fn reset(&mut self) {
        self.fbank.reset();
        self.model.reset();
        self.half = false;
    }

    /// Calls `out` once for every 40 ms step the new samples complete.
    pub fn append(&mut self, pcm: &[i16], mut out: impl FnMut(&[f32; CONTROLS])) {
        let Self { fbank, model, pair, half } = self;
        fbank.append(pcm, |feature| {
            let at = if *half { MEL_BINS } else { 0 };
            pair[at..at + MEL_BINS].copy_from_slice(feature);
            *half = !*half;
            if !*half {
                out(model.step(pair));
            }
        });
    }
}
