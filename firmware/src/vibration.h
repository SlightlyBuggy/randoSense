/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Vibration RMS from accelerometer samples. Plain C with no Zephyr
 * dependencies so it can be unit-tested on the host (firmware/tests/).
 *
 * Each sample is high-passed per axis to remove gravity and slow tilt, then
 * the squared magnitude of the remaining (dynamic) acceleration is summed in
 * sub-windows. When a sub-window closes, the RMS over the last
 * VIBRATION_SUBWINDOWS sub-windows is reported, giving a sliding window
 * that advances by one sub-window at a time.
 */
#ifndef RANDO_SENSE_VIBRATION_H_
#define RANDO_SENSE_VIBRATION_H_

#include <stdbool.h>
#include <stdint.h>

#define VIBRATION_SUBWINDOWS 10

struct vibration_filter {
	float alpha;
	float prev_in[3];
	float prev_out[3];
	bool primed;

	uint32_t samples_per_subwindow;
	float subwindow_sumsq;
	uint32_t subwindow_count;

	float ring_sumsq[VIBRATION_SUBWINDOWS];
	uint32_t ring_count[VIBRATION_SUBWINDOWS];
	uint8_t ring_pos;
	uint8_t ring_filled;
};

/*
 * sample_rate_hz: accelerometer output data rate.
 * highpass_hz: first-order high-pass cutoff (removes gravity).
 * samples_per_subwindow: samples per reporting step.
 */
void vibration_init(struct vibration_filter *filter, float sample_rate_hz,
		    float highpass_hz, uint32_t samples_per_subwindow);

/*
 * Add one sample (acceleration per axis, in g). Returns true when a
 * sub-window closes and the window is full, with the RMS of the dynamic
 * acceleration magnitude (in g) over the last VIBRATION_SUBWINDOWS
 * sub-windows written to *rms_g.
 */
bool vibration_add_sample(struct vibration_filter *filter, const float accel_g[3],
			  float *rms_g);

#endif /* RANDO_SENSE_VIBRATION_H_ */
