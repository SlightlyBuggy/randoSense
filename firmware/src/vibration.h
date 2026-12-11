/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Band-limited vibration RMS from accelerometer samples. Plain C with no
 * Zephyr dependencies so it can be unit-tested on the host (firmware/tests/).
 *
 * Each axis runs two filter chains of second-order Butterworth sections:
 * low band = high-pass at VIBRATION_LOW_HZ then low-pass at VIBRATION_SPLIT_HZ,
 * high band = high-pass at VIBRATION_SPLIT_HZ then low-pass at
 * VIBRATION_HIGH_HZ. Both remove gravity and slow tilt. The squared outputs of
 * all three axes are summed per band, and vibration_take() returns the RMS of
 * each band since the previous take, so the caller's timer sets the window.
 * Band edges are provisional; docs/packet-spec.md is the reference.
 *
 * The same take also reports the largest absolute single-axis reading
 * (including gravity) and whether any reading reached the clip threshold, so
 * hits beyond the accelerometer's range can be detected.
 */
#ifndef RANDO_SENSE_VIBRATION_H_
#define RANDO_SENSE_VIBRATION_H_

#include <stdbool.h>
#include <stdint.h>

#define VIBRATION_LOW_HZ 2.0f
#define VIBRATION_SPLIT_HZ 25.0f
#define VIBRATION_HIGH_HZ 200.0f

struct vibration_biquad {
	float b0, b1, b2, a1, a2;
	float z1, z2;
};

struct vibration_bands {
	struct vibration_biquad low_highpass[3];
	struct vibration_biquad low_lowpass[3];
	struct vibration_biquad high_highpass[3];
	struct vibration_biquad high_lowpass[3];
	float clip_threshold_g;
	bool primed;

	float low_sumsq;
	float high_sumsq;
	uint32_t count;
	float peak_abs_g;
	bool clipped;
};

struct vibration_report {
	float low_rms_g;
	float high_rms_g;
	/* Largest absolute single-axis reading, gravity included. */
	float peak_abs_g;
	/* A reading reached clip_threshold_g: the true peak may be higher. */
	bool clipped;
	/* Samples in the window; 0 means no data, with all values 0. */
	uint32_t samples;
};

/*
 * sample_rate_hz: accelerometer output data rate.
 * clip_threshold_g: absolute reading treated as the sensor's limit.
 */
void vibration_init(struct vibration_bands *bands, float sample_rate_hz,
		    float clip_threshold_g);

/* Add one sample (acceleration per axis, in g). */
void vibration_add_sample(struct vibration_bands *bands, const float accel_g[3]);

/* Report the window since the last take and start a new one. */
void vibration_take(struct vibration_bands *bands, struct vibration_report *report);

#endif /* RANDO_SENSE_VIBRATION_H_ */
