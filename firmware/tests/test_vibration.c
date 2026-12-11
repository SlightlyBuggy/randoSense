/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Host unit tests for vibration.c. Build and run from the repo root:
 *   cc -std=c11 -Wall -Wextra -Werror -I firmware/src \
 *     firmware/tests/test_vibration.c firmware/src/vibration.c -lm \
 *     -o /tmp/test_vibration && /tmp/test_vibration
 */
#include "vibration.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>

#define RATE_HZ 833.0f
#define CLIP_G 15.99f
#define PI_F 3.14159265f
#define SINE_RMS 0.70710678f

static int failures;

static void expect_near(const char *name, float actual, float expected, float tolerance)
{
	if (fabsf(actual - expected) > tolerance) {
		printf("FAIL %s: got %.5f, expected %.5f +/- %.5f\n", name, actual, expected,
		       tolerance);
		failures++;
	} else {
		printf("ok   %s: %.5f\n", name, actual);
	}
}

static void expect_true(const char *name, int condition)
{
	if (!condition) {
		printf("FAIL %s\n", name);
		failures++;
	} else {
		printf("ok   %s\n", name);
	}
}

/* Second-order Butterworth magnitudes (analog prototype). */
static float lowpass_gain(float f, float fc)
{
	float r = f / fc;

	return 1.0f / sqrtf(1.0f + r * r * r * r);
}

static float highpass_gain(float f, float fc)
{
	float r = f / fc;

	return r * r / sqrtf(1.0f + r * r * r * r);
}

struct tone {
	float freq_hz;
	float amplitude_g;
	int axis;
};

/*
 * Feed gravity (split across axes, as for a tilted mount) plus the given
 * tones. Runs 3 s to settle, discards that window, then reports a 2 s window.
 */
static void run(const struct tone *tones, int tone_count, struct vibration_report *report)
{
	static const float gravity[3] = {0.30f, -0.40f, 0.866f};
	struct vibration_bands bands;
	int settle = (int)(3.0f * RATE_HZ);
	int total = settle + (int)(2.0f * RATE_HZ);

	vibration_init(&bands, RATE_HZ, CLIP_G);
	for (int n = 0; n < total; n++) {
		float accel[3] = {gravity[0], gravity[1], gravity[2]};
		float t = (float)n / RATE_HZ;

		for (int i = 0; i < tone_count; i++) {
			accel[tones[i].axis] +=
				tones[i].amplitude_g * sinf(2.0f * PI_F * tones[i].freq_hz * t);
		}
		vibration_add_sample(&bands, accel);
		if (n == settle - 1) {
			vibration_take(&bands, report);
		}
	}
	vibration_take(&bands, report);
}

static void test_gravity_alone_is_silent(void)
{
	struct vibration_report report;

	run(NULL, 0, &report);
	expect_near("gravity: low band", report.low_rms_g, 0.0f, 0.001f);
	expect_near("gravity: high band", report.high_rms_g, 0.0f, 0.001f);
	expect_near("gravity: peak is the largest axis", report.peak_abs_g, 0.866f, 0.001f);
	expect_true("gravity: not clipped", !report.clipped);
	expect_true("gravity: 2 s of samples", report.samples == (uint32_t)(2.0f * RATE_HZ));
}

static void test_10hz_lands_in_low_band(void)
{
	const struct tone tone = {10.0f, 0.5f, 2};
	struct vibration_report report;

	run(&tone, 1, &report);
	expect_near("10 Hz: low band", report.low_rms_g,
		    0.5f * SINE_RMS * highpass_gain(10.0f, 2.0f) * lowpass_gain(10.0f, 25.0f),
		    0.01f);
	expect_near("10 Hz: high band leakage", report.high_rms_g,
		    0.5f * SINE_RMS * highpass_gain(10.0f, 25.0f) * lowpass_gain(10.0f, 200.0f),
		    0.01f);
}

static void test_80hz_lands_in_high_band(void)
{
	const struct tone tone = {80.0f, 0.5f, 0};
	struct vibration_report report;

	run(&tone, 1, &report);
	expect_near("80 Hz: high band", report.high_rms_g,
		    0.5f * SINE_RMS * highpass_gain(80.0f, 25.0f) * lowpass_gain(80.0f, 200.0f),
		    0.01f);
	expect_near("80 Hz: low band leakage", report.low_rms_g,
		    0.5f * SINE_RMS * lowpass_gain(80.0f, 25.0f), 0.01f);
}

static void test_bands_add_across_axes(void)
{
	const struct tone tones[] = {{10.0f, 0.4f, 0}, {10.0f, 0.3f, 1}, {80.0f, 1.0f, 2}};
	struct vibration_report report;
	float low_gain = highpass_gain(10.0f, 2.0f) * lowpass_gain(10.0f, 25.0f);

	run(tones, 3, &report);
	/* 0.4 and 0.3 on two axes combine like a 0.5 amplitude. */
	expect_near("two axes: low band", report.low_rms_g, 0.5f * SINE_RMS * low_gain, 0.02f);
	expect_near("two axes: high band", report.high_rms_g,
		    1.0f * SINE_RMS * highpass_gain(80.0f, 25.0f) * lowpass_gain(80.0f, 200.0f),
		    0.02f);
}

static void test_slow_tilt_is_removed(void)
{
	const struct tone tone = {0.5f, 0.3f, 1};
	struct vibration_report report;

	run(&tone, 1, &report);
	expect_true("0.5 Hz tilt: low band attenuated", report.low_rms_g < 0.02f);
	expect_true("0.5 Hz tilt: high band ~0", report.high_rms_g < 0.001f);
}

static void test_clip_and_peak_reset_each_window(void)
{
	struct vibration_bands bands;
	struct vibration_report report;
	const float rest[3] = {0.0f, 0.0f, 1.0f};
	const float hit[3] = {-16.0f, 2.0f, 1.0f};
	const float big[3] = {0.0f, 12.0f, 1.0f};

	vibration_init(&bands, RATE_HZ, CLIP_G);
	vibration_add_sample(&bands, rest);
	vibration_add_sample(&bands, hit);
	vibration_add_sample(&bands, rest);
	vibration_take(&bands, &report);
	expect_true("clip: flagged", report.clipped);
	expect_near("clip: peak", report.peak_abs_g, 16.0f, 0.001f);

	vibration_add_sample(&bands, big);
	vibration_take(&bands, &report);
	expect_true("next window: not clipped", !report.clipped);
	expect_near("next window: peak", report.peak_abs_g, 12.0f, 0.001f);

	vibration_take(&bands, &report);
	expect_true("empty window: no samples", report.samples == 0U);
	expect_near("empty window: low band", report.low_rms_g, 0.0f, 0.0f);
	expect_near("empty window: peak", report.peak_abs_g, 0.0f, 0.0f);
}

int main(void)
{
	test_gravity_alone_is_silent();
	test_10hz_lands_in_low_band();
	test_80hz_lands_in_high_band();
	test_bands_add_across_axes();
	test_slow_tilt_is_removed();
	test_clip_and_peak_reset_each_window();

	if (failures != 0) {
		printf("%d failure(s)\n", failures);
		return EXIT_FAILURE;
	}
	printf("all passed\n");
	return EXIT_SUCCESS;
}
