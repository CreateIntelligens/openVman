//! An audio thread that waits for the allocator drops sound, so `append` must never ask it for anything.

use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;

use mouth_core::model::WEIGHTS;
use mouth_core::MouthStream;

struct Counting;

// Per thread: the test harness allocates on its own threads meanwhile.
thread_local!(static CALLS: Cell<usize> = const { Cell::new(0) });

unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        CALLS.set(CALLS.get() + 1);
        System.alloc(layout)
    }
    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        CALLS.set(CALLS.get() + 1);
        System.dealloc(pointer, layout)
    }
    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, size: usize) -> *mut u8 {
        CALLS.set(CALLS.get() + 1);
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
    let before = CALLS.get();
    for size in [320, 1, 4096, 513, pcm.len()] {
        stream.reset();
        for chunk in pcm.chunks(size) {
            stream.append(chunk, |_| steps += 1);
        }
    }
    assert_eq!(CALLS.get(), before);
    assert_eq!(steps, 5 * 75);
}
