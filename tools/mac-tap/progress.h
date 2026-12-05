#ifndef HEARWIRE_TAP_PROGRESS_H
#define HEARWIRE_TAP_PROGRESS_H

#include <stdint.h>

typedef struct TapProgress TapProgress;

TapProgress *tap_progress_create(uint64_t now);
void tap_progress_destroy(TapProgress *progress);
void tap_progress_complete(TapProgress *progress, uint64_t now, uint64_t duck_until);
uint64_t tap_progress_last(const TapProgress *progress);
uint64_t tap_progress_duck_until(const TapProgress *progress);

#endif
