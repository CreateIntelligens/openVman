#ifndef MOUTH_CORE_H
#define MOUTH_CORE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* A stream belongs to one thread at a time. */
typedef struct MouthStream MouthStream;

/* Number of floats mouth_create expects. */
size_t mouth_weights_len(void);
/* NULL when the weights do not fit this version of the model. */
MouthStream *mouth_create(const float *weights, size_t len);
void mouth_destroy(MouthStream *stream);
/* Call before every new utterance. */
void mouth_reset(MouthStream *stream);
/* 16 kHz mono samples in, six floats per completed 40 ms step out. Allocates nothing, so an audio thread may call it.
 * room_steps counts steps, not floats: out must hold room_steps * 6 floats. Allow samples / 640 + 1 steps; the
 * return value is the number of steps completed, and those past room_steps are lost.
 * pcm and out must be aligned for their type and must not overlap. */
size_t mouth_append(MouthStream *stream, const int16_t *pcm, size_t samples, float *out, size_t room_steps);

#ifdef __cplusplus
}
#endif
#endif
