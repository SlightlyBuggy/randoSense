/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include "vibration.h"

#include <math.h>
#include <string.h>

#define PI_F 3.14159265f

void vibration_init(struct vibration_filter *filter, float sample_rate_hz,
		    float highpass_hz, uint32_t samples_per_subwindow)
{
	float rc = 1.0f / (2.0f * PI_F * highpass_hz);
	float dt = 1.0f / sample_rate_hz;

	memset(filter, 0, sizeof(*filter));
	filter->alpha = rc / (rc + dt);
	filter->samples_per_subwindow = samples_per_subwindow;
}

bool vibration_add_sample(struct vibration_filter *filter, const float accel_g[3],
			  float *rms_g)
{
	float magnitude_sq = 0.0f;
	float total_sumsq = 0.0f;
	uint32_t total_count = 0U;

	if (!filter->primed) {
		/* Start the high-pass at rest on the first sample, so gravity does
		 * not appear as a 1 g step at startup.
		 */
		for (int axis = 0; axis < 3; axis++) {
			filter->prev_in[axis] = accel_g[axis];
			filter->prev_out[axis] = 0.0f;
		}
		filter->primed = true;
	}

	for (int axis = 0; axis < 3; axis++) {
		float out = filter->alpha *
			(filter->prev_out[axis] + accel_g[axis] - filter->prev_in[axis]);

		filter->prev_in[axis] = accel_g[axis];
		filter->prev_out[axis] = out;
		magnitude_sq += out * out;
	}

	filter->subwindow_sumsq += magnitude_sq;
	filter->subwindow_count++;
	if (filter->subwindow_count < filter->samples_per_subwindow) {
		return false;
	}

	filter->ring_sumsq[filter->ring_pos] = filter->subwindow_sumsq;
	filter->ring_count[filter->ring_pos] = filter->subwindow_count;
	filter->ring_pos = (filter->ring_pos + 1U) % VIBRATION_SUBWINDOWS;
	if (filter->ring_filled < VIBRATION_SUBWINDOWS) {
		filter->ring_filled++;
	}
	filter->subwindow_sumsq = 0.0f;
	filter->subwindow_count = 0U;

	if (filter->ring_filled < VIBRATION_SUBWINDOWS) {
		return false;
	}

	for (int i = 0; i < VIBRATION_SUBWINDOWS; i++) {
		total_sumsq += filter->ring_sumsq[i];
		total_count += filter->ring_count[i];
	}
	*rms_g = sqrtf(total_sumsq / (float)total_count);
	return true;
}
