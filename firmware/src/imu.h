/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Minimal LSM6DS3TR-C accelerometer driver using the IMU's FIFO.
 *
 * The IMU samples at 833 Hz nominal into its FIFO and raises INT1 once
 * IMU_FIFO_THRESHOLD_SAMPLES samples are waiting; a thread then reads them in
 * one I2C burst. The CPU wakes about 10 times a second instead of once per
 * sample. Zephyr's lsm6dsl driver keeps the FIFO in bypass mode, so it is not
 * used.
 */
#ifndef RANDO_SENSE_IMU_H_
#define RANDO_SENSE_IMU_H_

#include <stdint.h>

/* Nominal output data rate. The IMU's oscillator sets the real rate, which
 * can be a few percent off (one board measured 875 Hz).
 */
#define IMU_RATE_HZ 833.0f

/* Largest reading at the ±16 g range: 32767 counts at 0.488 mg per count.
 * A reading this large may be a clipped hit.
 */
#define IMU_FULL_SCALE_G (32767.0f * 0.000488f)

/* About 100 ms of samples per wake-up. */
#define IMU_FIFO_THRESHOLD_SAMPLES 83U

/* Called from the IMU thread for each sample, in order, in g per axis. */
typedef void (*imu_sample_cb)(const float accel_g[3]);

/* Waits for the IMU to boot, configures it and starts streaming. */
int imu_start(imu_sample_cb callback);

struct imu_counters {
	uint32_t read_errors;
	uint32_t overruns;
	uint32_t wakeups;
};

/* Returns the counters accumulated since the last call and clears them. */
void imu_take_counters(struct imu_counters *counters);

#endif /* RANDO_SENSE_IMU_H_ */
