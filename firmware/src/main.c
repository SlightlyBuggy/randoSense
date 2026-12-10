/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>
#include <math.h>
#include <stdint.h>

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/util.h>

#include "imu.h"
#include "status_led.h"
#include "vibration.h"

LOG_MODULE_REGISTER(rando_sense, LOG_LEVEL_INF);

#define BT_UUID_RANDO_SENSE_SERVICE_VAL \
	BT_UUID_128_ENCODE(0x9c4a1000, 0x7b6d, 0x4ec1, 0x9e21, 0x2fb762a80000)
#define BT_UUID_RANDO_SENSE_VIBRATION_VAL \
	BT_UUID_128_ENCODE(0x9c4a1001, 0x7b6d, 0x4ec1, 0x9e21, 0x2fb762a80000)

static struct bt_uuid_128 rando_sense_service_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_SERVICE_VAL);
static struct bt_uuid_128 rando_sense_vibration_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_VIBRATION_VAL);

/* Removes gravity and slow tilt; provisional, see docs/packet-spec.md. */
#define HIGHPASS_HZ 2.0f
/* ~100 ms per notification; the reported RMS covers the last ~1 s. */
#define SAMPLES_PER_SUBWINDOW 83U
/* 0xFFFF is the FIT invalid value for uint16; never send it as a reading. */
#define MAX_RMS_MG 0xFFFEU
#define STATS_INTERVAL K_SECONDS(10)

static struct vibration_filter vibration;

static atomic_t notifications_enabled;
static atomic_t latest_rms_mg;
static atomic_t sample_count;
/* Sum of raw (unfiltered) acceleration magnitudes in mg, for the health log:
 * at rest the mean is gravity, 1000 mg in any orientation, which checks the
 * accelerometer's scaling.
 */
static atomic_t raw_magnitude_mg_sum;

static const struct bt_data advertising_data[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, BT_UUID_RANDO_SENSE_SERVICE_VAL),
};

static const struct bt_data scan_response_data[] = {
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME, sizeof(CONFIG_BT_DEVICE_NAME) - 1),
};

static void notification_work_handler(struct k_work *work);
K_WORK_DEFINE(notification_work, notification_work_handler);

static void notification_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	(void)attr;

	if ((value & BT_GATT_CCC_NOTIFY) != 0U) {
		LOG_INF("Notifications enabled");
		atomic_set(&notifications_enabled, 1);
		status_led_set(STATUS_LED_STREAMING);
	} else {
		LOG_INF("Notifications disabled");
		atomic_clear(&notifications_enabled);
		status_led_set(STATUS_LED_ADVERTISING);
		(void)k_work_cancel(&notification_work);
	}
}

BT_GATT_SERVICE_DEFINE(rando_sense_service,
	BT_GATT_PRIMARY_SERVICE(&rando_sense_service_uuid.uuid),
	BT_GATT_CHARACTERISTIC(&rando_sense_vibration_uuid.uuid,
		BT_GATT_CHRC_NOTIFY,
		BT_GATT_PERM_NONE,
		NULL, NULL, NULL),
	BT_GATT_CCC(notification_ccc_changed,
		BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
);

static void notification_work_handler(struct k_work *work)
{
	static uint16_t sequence;
	uint8_t payload[4];
	int err;

	(void)work;

	if (atomic_get(&notifications_enabled) == 0) {
		return;
	}

	sys_put_le16(sequence, &payload[0]);
	sys_put_le16((uint16_t)atomic_get(&latest_rms_mg), &payload[2]);
	sequence++;

	err = bt_gatt_notify(NULL, &rando_sense_service.attrs[2], payload, sizeof(payload));
	if (err != 0) {
		LOG_WRN("Vibration notification failed (%d)", err);
	}
}

/* Runs in the IMU thread for each accelerometer sample. */
static void on_accel_sample(const float accel_g[3])
{
	float rms_g;
	uint32_t rms_mg;

	atomic_inc(&sample_count);
	atomic_add(&raw_magnitude_mg_sum,
		   (atomic_val_t)(1000.0f * sqrtf(accel_g[0] * accel_g[0] +
						  accel_g[1] * accel_g[1] +
						  accel_g[2] * accel_g[2])));

	if (!vibration_add_sample(&vibration, accel_g, &rms_g)) {
		return;
	}

	rms_mg = (uint32_t)(rms_g * 1000.0f + 0.5f);
	atomic_set(&latest_rms_mg, (atomic_val_t)MIN(rms_mg, MAX_RMS_MG));
	if (atomic_get(&notifications_enabled) != 0) {
		k_work_submit(&notification_work);
	}
}

/* Periodic health log: sample rate, IMU wake-ups and errors, gravity check, RMS. */
static void stats_work_handler(struct k_work *work);
K_WORK_DELAYABLE_DEFINE(stats_work, stats_work_handler);

static void stats_work_handler(struct k_work *work)
{
	atomic_val_t samples = atomic_clear(&sample_count);
	atomic_val_t magnitude_sum = atomic_clear(&raw_magnitude_mg_sum);
	struct imu_counters counters;

	(void)work;
	imu_take_counters(&counters);
	LOG_INF("IMU: %ld Hz, %u wakeups/s, %u read errors, %u overruns, "
		"mean raw |a| %ld mg, vibration %ld mg RMS",
		(long)(samples / 10), counters.wakeups / 10U, counters.read_errors,
		counters.overruns, (long)(samples > 0 ? magnitude_sum / samples : 0),
		(long)atomic_get(&latest_rms_mg));
	k_work_schedule(&stats_work, STATS_INTERVAL);
}

static int start_advertising(void)
{
	return bt_le_adv_start(BT_LE_ADV_CONN_FAST_2,
		advertising_data, ARRAY_SIZE(advertising_data),
		scan_response_data, ARRAY_SIZE(scan_response_data));
}

static void connected(struct bt_conn *conn, uint8_t err)
{
	char addr[BT_ADDR_LE_STR_LEN];

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));
	if (err != 0U) {
		LOG_WRN("Connection to %s failed (0x%02x)", addr, err);
		return;
	}
	LOG_INF("Connected to %s", addr);
}

static void disconnected(struct bt_conn *conn, uint8_t reason)
{
	(void)conn;

	LOG_INF("Disconnected (reason 0x%02x)", reason);
	atomic_clear(&notifications_enabled);
	status_led_set(STATUS_LED_ADVERTISING);
	(void)k_work_cancel(&notification_work);
}

/*
 * Restart advertising once the connection object has been released. Doing it
 * from disconnected() fails with -ENOMEM because the connection still counts
 * against CONFIG_BT_MAX_CONN at that point.
 */
static void recycled(void)
{
	int err = start_advertising();

	if (err != 0 && err != -EALREADY) {
		LOG_ERR("Failed to restart advertising after disconnect (%d)", err);
		status_led_set(STATUS_LED_ERROR);
		return;
	}
	LOG_INF("Advertising restarted");
}

BT_CONN_CB_DEFINE(rando_sense_connection_callbacks) = {
	.connected = connected,
	.disconnected = disconnected,
	.recycled = recycled,
};

int main(void)
{
	int err = status_led_init();

	if (err != 0) {
		/* Not fatal: the sensor works without its status LED. */
		LOG_WRN("Status LED init failed (%d)", err);
	}

	vibration_init(&vibration, IMU_RATE_HZ, HIGHPASS_HZ, SAMPLES_PER_SUBWINDOW);
	err = imu_start(on_accel_sample);
	if (err != 0) {
		/* Do not advertise without a sensor: there is nothing real to send. */
		LOG_ERR("Accelerometer start failed (%d)", err);
		status_led_set(STATUS_LED_ERROR);
		return err;
	}
	k_work_schedule(&stats_work, STATS_INTERVAL);

	err = bt_enable(NULL);

	if (err != 0) {
		LOG_ERR("Bluetooth initialization failed (%d)", err);
		status_led_set(STATUS_LED_ERROR);
		return err;
	}

	err = start_advertising();
	if (err != 0) {
		LOG_ERR("Failed to start advertising (%d)", err);
		status_led_set(STATUS_LED_ERROR);
		return err;
	}
	status_led_set(STATUS_LED_ADVERTISING);

	LOG_INF("Advertising randoSense vibration service");
	return 0;
}
