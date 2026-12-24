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
/* 16 kHz mono samples in, six floats per completed 40 ms step out. Allow room for samples / 640 + 1 steps. */
size_t mouth_append(MouthStream *stream, const int16_t *pcm, size_t samples, float *out, size_t room);

#ifdef __cplusplus
}
#endif
#endif
