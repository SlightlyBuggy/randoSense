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
#define HIGHPASS_HZ 2.0f
#define SUBWINDOW 83U
#define PI_F 3.14159265f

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

/*
 * Feed `seconds` of gravity on z plus a sine of `amplitude_g` at `freq_hz`
 * on `axis`, returning the last reported RMS and the number of reports.
 */
static float run(float seconds, float freq_hz, float amplitude_g, int axis, int *reports)
{
	struct vibration_filter filter;
	float last = -1.0f;
	int samples = (int)(seconds * RATE_HZ);

	vibration_init(&filter, RATE_HZ, HIGHPASS_HZ, SUBWINDOW);
	*reports = 0;
	for (int n = 0; n < samples; n++) {
		float accel[3] = {0.0f, 0.0f, 1.0f};
		float rms;

		accel[axis] += amplitude_g * sinf(2.0f * PI_F * freq_hz * (float)n / RATE_HZ);
		if (vibration_add_sample(&filter, accel, &rms)) {
			last = rms;
			(*reports)++;
		}
	}
	return last;
}

int main(void)
{
	int reports;
	float rms;

	/* Gravity alone, any orientation: nothing after the high-pass. */
	rms = run(5.0f, 0.0f, 0.0f, 2, &reports);
	expect_near("gravity only reads ~0", rms, 0.0f, 0.001f);

	/* No report until the 1 s window is full, then one per sub-window. */
	rms = run((float)(SUBWINDOW * VIBRATION_SUBWINDOWS - 1U) / RATE_HZ, 0.0f, 0.0f, 2,
		  &reports);
	expect_near("no report before window fills", (float)reports, 0.0f, 0.0f);
	rms = run((float)(SUBWINDOW * (VIBRATION_SUBWINDOWS + 4U)) / RATE_HZ, 0.0f, 0.0f, 2,
		  &reports);
	expect_near("one report per sub-window once full", (float)reports, 5.0f, 0.0f);

	/* A sine well above the cutoff reads amplitude / sqrt(2). */
	rms = run(5.0f, 30.0f, 0.5f, 2, &reports);
	expect_near("30 Hz 0.5 g on z", rms, 0.5f / sqrtf(2.0f), 0.005f);
	rms = run(5.0f, 120.0f, 2.0f, 0, &reports);
	expect_near("120 Hz 2 g on x", rms, 2.0f / sqrtf(2.0f), 0.02f);

	/* Slow tilt-like motion is attenuated (first-order: 0.5 Hz -> ~24%). */
	rms = run(10.0f, 0.5f, 0.5f, 1, &reports);
	if (rms > 0.5f / sqrtf(2.0f) * 0.3f) {
		printf("FAIL 0.5 Hz is not attenuated: %.5f\n", rms);
		failures++;
	} else {
		printf("ok   0.5 Hz attenuated: %.5f\n", rms);
	}

	if (failures != 0) {
		printf("%d failure(s)\n", failures);
		return EXIT_FAILURE;
	}
	printf("all passed\n");
	return EXIT_SUCCESS;
}
