//! An audio thread that waits for the allocator drops sound, so `append` must never ask it for anything.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering};

use mouth_core::model::WEIGHTS;
use mouth_core::MouthStream;

struct Counting;
static CALLS: AtomicUsize = AtomicUsize::new(0);

unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        CALLS.fetch_add(1, Ordering::Relaxed);
        System.alloc(layout)
    }
    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        CALLS.fetch_add(1, Ordering::Relaxed);
        System.dealloc(pointer, layout)
    }
    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        CALLS.fetch_add(1, Ordering::Relaxed);
        System.realloc(pointer, layout, size)
    }
}

#[global_allocator]
static ALLOCATOR: Counting = Counting;

#[test]
fn append_and_reset_never_allocate() {
    let mut stream = MouthStream::new(&vec![0.01; WEIGHTS]).unwrap();
    let pcm: Vec<i16> = (0..48_000).map(|i| (i * 137) as i16).collect();
    let mut steps = 0;
    let before = CALLS.load(Ordering::Relaxed);
    for size in [320, 1, 4096, 513, pcm.len()] {
        stream.reset();
        for chunk in pcm.chunks(size) {
            stream.append(chunk, |_| steps += 1);
        }
    }
    assert_eq!(CALLS.load(Ordering::Relaxed), before);
    assert_eq!(steps, 5 * 75);
}
