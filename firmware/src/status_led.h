/*
 * SPDX-License-Identifier: Apache-2.0
 *
 * Status on the XIAO's RGB LED. Short flashes keep the average current low.
 *   White, 0.3 s at power-on   booting
 *   Blue flash every 1 s       advertising, waiting for the Edge
 *   Green flash every 2 s      connected and streaming
 *   Red, fast blink            error (IMU or Bluetooth failed to start)
 */
#ifndef RANDO_SENSE_STATUS_LED_H_
#define RANDO_SENSE_STATUS_LED_H_

enum status_led_state {
	STATUS_LED_OFF,
	STATUS_LED_ADVERTISING,
	STATUS_LED_STREAMING,
	STATUS_LED_ERROR,
};

/* Configures the LEDs and shows the power-on flash (blocks ~0.3 s). */
int status_led_init(void);

/* Safe to call from any thread, including Bluetooth callbacks. */
void status_led_set(enum status_led_state state);

#endif /* RANDO_SENSE_STATUS_LED_H_ */
