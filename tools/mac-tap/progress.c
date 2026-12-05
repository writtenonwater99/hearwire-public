#include "progress.h"
#include <stdatomic.h>
#include <stdlib.h>

// Both supported macOS architectures provide lock-free 64-bit atomics. The IOProc
// must be able to read the deadlines even when the control loop is stuck.
_Static_assert(ATOMIC_LONG_LOCK_FREE == 2 && ATOMIC_LLONG_LOCK_FREE == 2,
               "tap progress requires lock-free 64-bit atomics");

struct TapProgress {
    _Atomic uint64_t last;
    _Atomic uint64_t duck_until;
};

TapProgress *tap_progress_create(uint64_t now) {
    TapProgress *progress = malloc(sizeof(*progress));
    if (progress != NULL) {
        atomic_init(&progress->last, now);
        atomic_init(&progress->duck_until, 0);
    }
    return progress;
}

void tap_progress_destroy(TapProgress *progress) {
    free(progress);
}

void tap_progress_complete(TapProgress *progress, uint64_t now, uint64_t duck_until) {
    atomic_store_explicit(&progress->duck_until, duck_until, memory_order_release);
    atomic_store_explicit(&progress->last, now, memory_order_release);
}

uint64_t tap_progress_last(const TapProgress *progress) {
    return atomic_load_explicit(&progress->last, memory_order_acquire);
}

uint64_t tap_progress_duck_until(const TapProgress *progress) {
    return atomic_load_explicit(&progress->duck_until, memory_order_acquire);
}
