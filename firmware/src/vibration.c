/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include "vibration.h"

#include <math.h>
#include <string.h>

#define PI_F 3.14159265f
/* Butterworth: Q = 1/sqrt(2). */
#define BUTTERWORTH_Q 0.70710678f

/* Second-order sections from the RBJ audio EQ cookbook (bilinear transform
 * with the cutoff pre-warped, so the -3 dB point lands at cutoff_hz).
 */
static void biquad_design(struct vibration_biquad *q, float sample_rate_hz, float cutoff_hz,
			  bool highpass)
{
	float w0 = 2.0f * PI_F * cutoff_hz / sample_rate_hz;
	float cos_w0 = cosf(w0);
	float alpha = sinf(w0) / (2.0f * BUTTERWORTH_Q);
	float a0 = 1.0f + alpha;
	float b_side = highpass ? (1.0f + cos_w0) / 2.0f : (1.0f - cos_w0) / 2.0f;
	float b_mid = highpass ? -(1.0f + cos_w0) : (1.0f - cos_w0);

	q->b0 = b_side / a0;
	q->b1 = b_mid / a0;
	q->b2 = b_side / a0;
	q->a1 = -2.0f * cos_w0 / a0;
	q->a2 = (1.0f - alpha) / a0;
	q->z1 = 0.0f;
	q->z2 = 0.0f;
}

/* Set the state as if the input had been constant at x forever. */
static void biquad_settle(struct vibration_biquad *q, float x)
{
	float dc_gain = (q->b0 + q->b1 + q->b2) / (1.0f + q->a1 + q->a2);
	float y = dc_gain * x;

	q->z2 = q->b2 * x - q->a2 * y;
	q->z1 = y - q->b0 * x;
}

/* Transposed direct form II. */
static float biquad_step(struct vibration_biquad *q, float x)
{
	float y = q->b0 * x + q->z1;

	q->z1 = q->b1 * x - q->a1 * y + q->z2;
	q->z2 = q->b2 * x - q->a2 * y;
	return y;
}

void vibration_init(struct vibration_bands *bands, float sample_rate_hz,
		    float clip_threshold_g)
{
	memset(bands, 0, sizeof(*bands));
	for (int axis = 0; axis < 3; axis++) {
		biquad_design(&bands->low_highpass[axis], sample_rate_hz, VIBRATION_LOW_HZ, true);
		biquad_design(&bands->low_lowpass[axis], sample_rate_hz, VIBRATION_SPLIT_HZ,
			      false);
		biquad_design(&bands->high_highpass[axis], sample_rate_hz, VIBRATION_SPLIT_HZ,
			      true);
		biquad_design(&bands->high_lowpass[axis], sample_rate_hz, VIBRATION_HIGH_HZ,
			      false);
	}
	bands->clip_threshold_g = clip_threshold_g;
}

void vibration_add_sample(struct vibration_bands *bands, const float accel_g[3])
{
	if (!bands->primed) {
		/* Start the high-passes at rest on the first sample, so gravity
		 * does not appear as a 1 g step at startup. Their outputs are 0,
		 * so the low-passes after them already start at rest.
		 */
		for (int axis = 0; axis < 3; axis++) {
			biquad_settle(&bands->low_highpass[axis], accel_g[axis]);
			biquad_settle(&bands->high_highpass[axis], accel_g[axis]);
		}
		bands->primed = true;
	}

	for (int axis = 0; axis < 3; axis++) {
		float x = accel_g[axis];
		float low = biquad_step(&bands->low_lowpass[axis],
					biquad_step(&bands->low_highpass[axis], x));
		float high = biquad_step(&bands->high_lowpass[axis],
					 biquad_step(&bands->high_highpass[axis], x));
		float magnitude = fabsf(x);

		bands->low_sumsq += low * low;
		bands->high_sumsq += high * high;
		if (magnitude > bands->peak_abs_g) {
			bands->peak_abs_g = magnitude;
		}
		if (magnitude >= bands->clip_threshold_g) {
			bands->clipped = true;
		}
	}
	bands->count++;
}

void vibration_take(struct vibration_bands *bands, struct vibration_report *report)
{
	report->samples = bands->count;
	if (bands->count > 0U) {
		report->low_rms_g = sqrtf(bands->low_sumsq / (float)bands->count);
		report->high_rms_g = sqrtf(bands->high_sumsq / (float)bands->count);
	} else {
		report->low_rms_g = 0.0f;
		report->high_rms_g = 0.0f;
	}
	report->peak_abs_g = bands->peak_abs_g;
	report->clipped = bands->clipped;

	bands->low_sumsq = 0.0f;
	bands->high_sumsq = 0.0f;
	bands->count = 0U;
	bands->peak_abs_g = 0.0f;
	bands->clipped = false;
}
