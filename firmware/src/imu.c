/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Register values are from the LSM6DS3TR-C datasheet (ST DS12210).
 */

#include "imu.h"

#include <errno.h>
#include <stdbool.h>

#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/util.h>

LOG_MODULE_REGISTER(imu, LOG_LEVEL_INF);

#define IMU_NODE DT_NODELABEL(lsm6ds3tr_c)

#define REG_FIFO_CTRL1 0x06
#define REG_FIFO_CTRL2 0x07
#define REG_FIFO_CTRL3 0x08
#define REG_FIFO_CTRL4 0x09
#define REG_FIFO_CTRL5 0x0A
#define REG_INT1_CTRL 0x0D
#define REG_WHO_AM_I 0x0F
#define REG_CTRL1_XL 0x10
#define REG_CTRL2_G 0x11
#define REG_CTRL3_C 0x12
#define REG_FIFO_STATUS1 0x3A /* STATUS1..4 are consecutive */
#define REG_FIFO_DATA_OUT_L 0x3E

#define WHO_AM_I_VALUE 0x6A

#define CTRL3_C_SW_RESET BIT(0)
#define CTRL3_C_IF_INC BIT(2)
#define CTRL3_C_BDU BIT(6)

/* ODR_XL = 0111 (833 Hz), FS_XL = 01 (+/-16 g). */
#define CTRL1_XL_833HZ_16G 0x74
/* Accelerometer into the FIFO without decimation; gyro not stored. */
#define FIFO_CTRL3_XL_ONLY 0x01
/* ODR_FIFO = 0111 (833 Hz), FIFO_MODE = 110 (continuous). */
#define FIFO_CTRL5_833HZ_CONTINUOUS ((0x7 << 3) | 0x6)
#define FIFO_CTRL5_BYPASS 0x00
#define INT1_CTRL_FIFO_THRESHOLD BIT(3)

#define FIFO_STATUS2_OVER_RUN BIT(6)
#define FIFO_STATUS2_DIFF_HIGH_MASK 0x07
#define FIFO_STATUS4_PATTERN_HIGH_MASK 0x03

#define MG_PER_LSB_16G 0.488f
#define WORDS_PER_SAMPLE 3U
#define BYTES_PER_SAMPLE (WORDS_PER_SAMPLE * 2U)
/* Read in chunks a little larger than one threshold's worth. */
#define MAX_SAMPLES_PER_READ 100U

#define BOOT_POLL_MS 5
#define BOOT_TIMEOUT_MS 500
/* Safety net if an interrupt is ever missed; normally INT1 wakes the thread
 * every ~100 ms first.
 */
#define FALLBACK_POLL_MS 250

#define THREAD_STACK_SIZE 2048
#define THREAD_PRIORITY K_PRIO_PREEMPT(7)

static const struct i2c_dt_spec bus = I2C_DT_SPEC_GET(IMU_NODE);
static const struct gpio_dt_spec int1 = GPIO_DT_SPEC_GET(IMU_NODE, irq_gpios);

static imu_sample_cb sample_callback;
static struct gpio_callback int1_callback;
static K_SEM_DEFINE(fifo_ready, 0, 1);
static K_THREAD_STACK_DEFINE(thread_stack, THREAD_STACK_SIZE);
static struct k_thread thread;
static uint8_t fifo_buffer[MAX_SAMPLES_PER_READ * BYTES_PER_SAMPLE];

static atomic_t read_errors;
static atomic_t overruns;
static atomic_t wakeups;

static int write_reg(uint8_t reg, uint8_t value)
{
	return i2c_reg_write_byte_dt(&bus, reg, value);
}

/*
 * The board powers the IMU from a GPIO-switched rail at boot but waits only
 * 3 ms, while the IMU needs longer before it answers on I2C.
 */
static int wait_for_boot(void)
{
	for (int waited_ms = 0; waited_ms <= BOOT_TIMEOUT_MS; waited_ms += BOOT_POLL_MS) {
		uint8_t who_am_i;

		if (i2c_reg_read_byte_dt(&bus, REG_WHO_AM_I, &who_am_i) == 0) {
			if (who_am_i != WHO_AM_I_VALUE) {
				LOG_ERR("Unexpected WHO_AM_I 0x%02x", who_am_i);
				return -ENODEV;
			}
			LOG_INF("IMU answered after ~%d ms", waited_ms);
			return 0;
		}
		k_msleep(BOOT_POLL_MS);
	}
	LOG_ERR("IMU did not answer on I2C within %d ms", BOOT_TIMEOUT_MS);
	return -ETIMEDOUT;
}

static int configure(void)
{
	uint8_t ctrl3;
	int err;

	err = write_reg(REG_CTRL3_C, CTRL3_C_SW_RESET);
	for (int i = 0; err == 0 && i < 10; i++) {
		k_msleep(1);
		err = i2c_reg_read_byte_dt(&bus, REG_CTRL3_C, &ctrl3);
		if (err == 0 && (ctrl3 & CTRL3_C_SW_RESET) == 0U) {
			break;
		}
	}
	if (err != 0) {
		return err;
	}

	/* Block data update, and auto-increment for burst reads. Burst reads of
	 * FIFO_DATA_OUT stay on the FIFO output registers.
	 */
	const uint8_t sequence[][2] = {
		{REG_CTRL3_C, CTRL3_C_BDU | CTRL3_C_IF_INC},
		{REG_CTRL2_G, 0x00}, /* gyroscope off */
		{REG_FIFO_CTRL5, FIFO_CTRL5_BYPASS}, /* empties the FIFO */
		{REG_FIFO_CTRL1, (IMU_FIFO_THRESHOLD_SAMPLES * WORDS_PER_SAMPLE) & 0xFF},
		{REG_FIFO_CTRL2, ((IMU_FIFO_THRESHOLD_SAMPLES * WORDS_PER_SAMPLE) >> 8) & 0x07},
		{REG_FIFO_CTRL3, FIFO_CTRL3_XL_ONLY},
		{REG_FIFO_CTRL4, 0x00},
		{REG_INT1_CTRL, INT1_CTRL_FIFO_THRESHOLD},
		{REG_CTRL1_XL, CTRL1_XL_833HZ_16G},
		{REG_FIFO_CTRL5, FIFO_CTRL5_833HZ_CONTINUOUS},
	};

	for (size_t i = 0; i < ARRAY_SIZE(sequence); i++) {
		err = write_reg(sequence[i][0], sequence[i][1]);
		if (err != 0) {
			LOG_ERR("Write 0x%02x to register 0x%02x failed (%d)", sequence[i][1],
				sequence[i][0], err);
			return err;
		}
	}
	return 0;
}

/* Reads FIFO_STATUS1..4: unread word count, and which axis is next (0 = X). */
static int read_fifo_status(uint16_t *words, uint16_t *pattern)
{
	uint8_t status[4];
	int err = i2c_burst_read_dt(&bus, REG_FIFO_STATUS1, status, sizeof(status));

	if (err != 0) {
		return err;
	}
	if ((status[1] & FIFO_STATUS2_OVER_RUN) != 0U) {
		atomic_inc(&overruns);
	}
	*words = status[0] | ((status[1] & FIFO_STATUS2_DIFF_HIGH_MASK) << 8);
	*pattern = status[2] | ((status[3] & FIFO_STATUS4_PATTERN_HIGH_MASK) << 8);
	return 0;
}

/*
 * Reads samples until fewer than a threshold's worth remain, so INT1 drops.
 * Returns false on an I2C error.
 */
static bool drain_fifo(void)
{
	int realignments = 0;

	for (;;) {
		uint16_t words;
		uint16_t pattern;
		uint32_t samples;

		if (read_fifo_status(&words, &pattern) != 0) {
			atomic_inc(&read_errors);
			return false;
		}

		if (pattern != 0U) {
			/* Not at an X word (only after an overrun or a failed read):
			 * discard words up to the next X so axes stay aligned.
			 */
			uint8_t discard[BYTES_PER_SAMPLE];
			uint16_t skip = WORDS_PER_SAMPLE - (pattern % WORDS_PER_SAMPLE);

			if (skip > words || ++realignments > 2 ||
			    i2c_burst_read_dt(&bus, REG_FIFO_DATA_OUT_L, discard, skip * 2U) != 0) {
				atomic_inc(&read_errors);
				return false;
			}
			continue;
		}

		samples = MIN(words / WORDS_PER_SAMPLE, MAX_SAMPLES_PER_READ);
		if (samples == 0U) {
			return true;
		}
		if (i2c_burst_read_dt(&bus, REG_FIFO_DATA_OUT_L, fifo_buffer,
				      samples * BYTES_PER_SAMPLE) != 0) {
			atomic_inc(&read_errors);
			return false;
		}

		for (uint32_t i = 0; i < samples; i++) {
			const uint8_t *raw = &fifo_buffer[i * BYTES_PER_SAMPLE];
			float accel_g[3];

			for (int axis = 0; axis < 3; axis++) {
				int16_t counts = (int16_t)sys_get_le16(&raw[axis * 2]);

				accel_g[axis] = (float)counts * (MG_PER_LSB_16G / 1000.0f);
			}
			sample_callback(accel_g);
		}

		if (words / WORDS_PER_SAMPLE - samples < IMU_FIFO_THRESHOLD_SAMPLES) {
			return true;
		}
	}
}

static void int1_isr(const struct device *port, struct gpio_callback *cb, uint32_t pins)
{
	(void)port;
	(void)cb;
	(void)pins;

	/* INT1 is level-triggered and stays high until the FIFO is drained, so
	 * mask it here and unmask it from the thread afterwards.
	 */
	(void)gpio_pin_interrupt_configure_dt(&int1, GPIO_INT_DISABLE);
	k_sem_give(&fifo_ready);
}

static void imu_thread(void *p1, void *p2, void *p3)
{
	(void)p1;
	(void)p2;
	(void)p3;

	for (;;) {
		(void)k_sem_take(&fifo_ready, K_MSEC(FALLBACK_POLL_MS));
		atomic_inc(&wakeups);
		if (!drain_fifo()) {
			/* INT1 may still be high; back off so a failing bus does not
			 * turn the level interrupt into a busy loop.
			 */
			k_msleep(10);
		}
		(void)gpio_pin_interrupt_configure_dt(&int1, GPIO_INT_LEVEL_ACTIVE);
	}
}

int imu_start(imu_sample_cb callback)
{
	int err;

	if (!i2c_is_ready_dt(&bus) || !gpio_is_ready_dt(&int1)) {
		return -ENODEV;
	}

	err = wait_for_boot();
	if (err != 0) {
		return err;
	}

	err = gpio_pin_configure_dt(&int1, GPIO_INPUT);
	if (err != 0) {
		return err;
	}
	gpio_init_callback(&int1_callback, int1_isr, BIT(int1.pin));
	err = gpio_add_callback(int1.port, &int1_callback);
	if (err != 0) {
		return err;
	}

	sample_callback = callback;
	err = configure();
	if (err != 0) {
		return err;
	}

	k_thread_create(&thread, thread_stack, K_THREAD_STACK_SIZEOF(thread_stack), imu_thread,
			NULL, NULL, NULL, THREAD_PRIORITY, 0, K_NO_WAIT);
	k_thread_name_set(&thread, "imu");
	return gpio_pin_interrupt_configure_dt(&int1, GPIO_INT_LEVEL_ACTIVE);
}

void imu_take_counters(struct imu_counters *counters)
{
	counters->read_errors = (uint32_t)atomic_clear(&read_errors);
	counters->overruns = (uint32_t)atomic_clear(&overruns);
	counters->wakeups = (uint32_t)atomic_clear(&wakeups);
}
