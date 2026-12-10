/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include "status_led.h"

#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/util.h>

#define RED BIT(0)
#define GREEN BIT(1)
#define BLUE BIT(2)

#define POWER_ON_FLASH_MS 300

static const struct gpio_dt_spec leds[] = {
	GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios), /* red */
	GPIO_DT_SPEC_GET(DT_ALIAS(led1), gpios), /* green */
	GPIO_DT_SPEC_GET(DT_ALIAS(led2), gpios), /* blue */
};

struct pattern {
	uint8_t colors;
	uint16_t on_ms;
	uint16_t period_ms;
};

static const struct pattern patterns[] = {
	[STATUS_LED_OFF] = {0, 0, 0},
	[STATUS_LED_ADVERTISING] = {BLUE, 50, 1000},
	[STATUS_LED_STREAMING] = {GREEN, 50, 2000},
	[STATUS_LED_ERROR] = {RED, 125, 250},
};

static atomic_t current_state = ATOMIC_INIT(STATUS_LED_OFF);
static atomic_t restart;
static bool lit; /* only touched by blink_work_handler */

static void show(uint8_t colors)
{
	for (size_t i = 0; i < ARRAY_SIZE(leds); i++) {
		(void)gpio_pin_set_dt(&leds[i], (colors & BIT(i)) != 0U);
	}
}

static void blink_work_handler(struct k_work *work);
static K_WORK_DELAYABLE_DEFINE(blink_work, blink_work_handler);

/* Runs on the system work queue, so the LED keeps going after main() returns. */
static void blink_work_handler(struct k_work *work)
{
	const struct pattern *pattern = &patterns[atomic_get(&current_state)];

	(void)work;

	/* A state change restarts the pattern from "off", so it shows at once. */
	if (atomic_clear(&restart) != 0) {
		lit = false;
	}

	if (pattern->period_ms == 0U) {
		show(0);
		lit = false;
		return;
	}

	lit = !lit;
	show(lit ? pattern->colors : 0);
	k_work_schedule(&blink_work,
		K_MSEC(lit ? pattern->on_ms : pattern->period_ms - pattern->on_ms));
}

int status_led_init(void)
{
	for (size_t i = 0; i < ARRAY_SIZE(leds); i++) {
		int err;

		if (!gpio_is_ready_dt(&leds[i])) {
			return -ENODEV;
		}
		err = gpio_pin_configure_dt(&leds[i], GPIO_OUTPUT_INACTIVE);
		if (err != 0) {
			return err;
		}
	}

	show(RED | GREEN | BLUE);
	k_msleep(POWER_ON_FLASH_MS);
	show(0);
	return 0;
}

void status_led_set(enum status_led_state state)
{
	if (atomic_set(&current_state, state) == (atomic_val_t)state) {
		return;
	}
	atomic_set(&restart, 1);
	k_work_reschedule(&blink_work, K_NO_WAIT);
}
