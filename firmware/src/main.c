/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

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
/* Packet v1 characteristic. The retired 4-byte smoke-test characteristic was
 * 9c4a1001-...; a new UUID keeps old data fields from misreading v1 packets.
 */
#define BT_UUID_RANDO_SENSE_PACKET_VAL \
	BT_UUID_128_ENCODE(0x9c4a1002, 0x7b6d, 0x4ec1, 0x9e21, 0x2fb762a80000)

static struct bt_uuid_128 rando_sense_service_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_SERVICE_VAL);
static struct bt_uuid_128 rando_sense_packet_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_PACKET_VAL);

/* Packet v1 layout and scaling: docs/packet-spec.md. */
#define PACKET_VERSION 0x01U
#define PACKET_SIZE 12U
#define FLAG_IMU_OK BIT(1)
#define FLAG_IMU_CLIPPED BIT(2)
/* 0xFFFF is the FIT invalid value for uint16; never send it as a reading. */
#define MAX_RMS_MG 0xFFFEU
#define MAX_PEAK_TENTHS_G 0xFFU
#define REPORT_INTERVAL K_SECONDS(1)
/* Fewer samples than this in a 1 s report means the IMU is not sampling. */
#define MIN_SAMPLES_PER_REPORT ((uint32_t)(IMU_RATE_HZ / 2.0f))
/*
 * Flag clipping for readings within 0.5% of full scale (about 15.9 g). The
 * output can top out a few counts short of the nominal 32767 (a bench tap
 * read 15.989 g), and a reading that close may already be cut off.
 */
#define CLIP_THRESHOLD_G (0.995f * IMU_FULL_SCALE_G)
#define STATS_INTERVAL K_SECONDS(10)

/*
 * Ask the central for a 400-500 ms connection interval: one notification a
 * second does not need the default ~50 ms, and fewer connection events save
 * radio power. The central may refuse; the link works either way.
 */
static const struct bt_le_conn_param preferred_conn_param =
	BT_LE_CONN_PARAM_INIT(320, 400, 0, 600);

/* The IMU thread adds samples; the report work takes them. */
static struct k_spinlock vibration_lock;
static struct vibration_bands vibration;

static struct k_spinlock packet_lock;
static uint8_t latest_packet[PACKET_SIZE];
static struct vibration_report latest_report;
/* Largest values of any 1 s report since the last health log. */
static struct vibration_report max_report;

static atomic_t notifications_enabled;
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
	}
}

static ssize_t read_packet(struct bt_conn *conn, const struct bt_gatt_attr *attr, void *buf,
			   uint16_t len, uint16_t offset)
{
	uint8_t packet[PACKET_SIZE];
	k_spinlock_key_t key = k_spin_lock(&packet_lock);

	memcpy(packet, latest_packet, sizeof(packet));
	k_spin_unlock(&packet_lock, key);
	return bt_gatt_attr_read(conn, attr, buf, len, offset, packet, sizeof(packet));
}

BT_GATT_SERVICE_DEFINE(rando_sense_service,
	BT_GATT_PRIMARY_SERVICE(&rando_sense_service_uuid.uuid),
	BT_GATT_CHARACTERISTIC(&rando_sense_packet_uuid.uuid,
		BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
		BT_GATT_PERM_READ,
		read_packet, NULL, NULL),
	BT_GATT_CCC(notification_ccc_changed,
		BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
);

static uint16_t to_mg(float g)
{
	float mg = g * 1000.0f + 0.5f;

	return mg >= (float)MAX_RMS_MG ? MAX_RMS_MG : (uint16_t)mg;
}

static void build_packet(uint8_t packet[PACKET_SIZE], uint8_t sequence,
			 const struct vibration_report *report)
{
	bool imu_ok = report->samples >= MIN_SAMPLES_PER_REPORT;
	float peak_tenths = report->peak_abs_g * 10.0f + 0.5f;
	uint8_t flags = 0U;

	memset(packet, 0, PACKET_SIZE);
	packet[0] = PACKET_VERSION;
	packet[1] = sequence;
	if (imu_ok) {
		flags |= FLAG_IMU_OK;
		if (report->clipped) {
			flags |= FLAG_IMU_CLIPPED;
		}
		sys_put_le16(to_mg(report->low_rms_g), &packet[2]);
		sys_put_le16(to_mg(report->high_rms_g), &packet[4]);
		packet[11] = peak_tenths >= (float)MAX_PEAK_TENTHS_G ?
			MAX_PEAK_TENTHS_G : (uint8_t)peak_tenths;
	}
	/* Bytes 6-9: wind speed and direction, 0 until there is a wind sensor. */
	packet[10] = flags;
}

/* Once a second: close the vibration window, publish and notify a packet. */
static void report_work_handler(struct k_work *work)
{
	static uint8_t sequence;
	struct vibration_report report;
	uint8_t packet[PACKET_SIZE];
	k_spinlock_key_t key;
	int err;

	(void)work;

	key = k_spin_lock(&vibration_lock);
	vibration_take(&vibration, &report);
	k_spin_unlock(&vibration_lock, key);

	build_packet(packet, sequence, &report);
	sequence++;

	key = k_spin_lock(&packet_lock);
	memcpy(latest_packet, packet, sizeof(packet));
	latest_report = report;
	max_report.low_rms_g = MAX(max_report.low_rms_g, report.low_rms_g);
	max_report.high_rms_g = MAX(max_report.high_rms_g, report.high_rms_g);
	max_report.peak_abs_g = MAX(max_report.peak_abs_g, report.peak_abs_g);
	max_report.clipped = max_report.clipped || report.clipped;
	k_spin_unlock(&packet_lock, key);

	if (atomic_get(&notifications_enabled) == 0) {
		return;
	}
	err = bt_gatt_notify(NULL, &rando_sense_service.attrs[2], packet, sizeof(packet));
	if (err != 0) {
		LOG_WRN("Packet notification failed (%d)", err);
	}
}

K_WORK_DEFINE(report_work, report_work_handler);

static void report_timer_expired(struct k_timer *timer)
{
	(void)timer;
	k_work_submit(&report_work);
}

/* A periodic timer keeps the 1 s windows from drifting. */
K_TIMER_DEFINE(report_timer, report_timer_expired, NULL);

/* Runs in the IMU thread for each accelerometer sample. */
static void on_accel_sample(const float accel_g[3])
{
	k_spinlock_key_t key;

	atomic_inc(&sample_count);
	atomic_add(&raw_magnitude_mg_sum,
		   (atomic_val_t)(1000.0f * sqrtf(accel_g[0] * accel_g[0] +
						  accel_g[1] * accel_g[1] +
						  accel_g[2] * accel_g[2])));

	key = k_spin_lock(&vibration_lock);
	vibration_add_sample(&vibration, accel_g);
	k_spin_unlock(&vibration_lock, key);
}

/* Periodic health log: sample rate, IMU wake-ups and errors, gravity check, last report. */
static void stats_work_handler(struct k_work *work);
K_WORK_DELAYABLE_DEFINE(stats_work, stats_work_handler);

static void stats_work_handler(struct k_work *work)
{
	atomic_val_t samples = atomic_clear(&sample_count);
	atomic_val_t magnitude_sum = atomic_clear(&raw_magnitude_mg_sum);
	struct imu_counters counters;
	struct vibration_report report;
	struct vibration_report peak;
	k_spinlock_key_t key;

	(void)work;
	imu_take_counters(&counters);
	key = k_spin_lock(&packet_lock);
	report = latest_report;
	peak = max_report;
	max_report = (struct vibration_report){0};
	k_spin_unlock(&packet_lock, key);

	LOG_INF("IMU: %ld Hz, %u wakeups/s, %u read errors, %u overruns, "
		"mean raw |a| %ld mg",
		(long)(samples / 10), counters.wakeups / 10U, counters.read_errors,
		counters.overruns, (long)(samples > 0 ? magnitude_sum / samples : 0));
	LOG_INF("Last second: low %u mg, high %u mg RMS, peak %u mg%s",
		to_mg(report.low_rms_g), to_mg(report.high_rms_g), to_mg(report.peak_abs_g),
		report.clipped ? " (clipped)" : "");
	LOG_INF("Max over 10 s: low %u mg, high %u mg RMS, peak %u mg%s",
		to_mg(peak.low_rms_g), to_mg(peak.high_rms_g), to_mg(peak.peak_abs_g),
		peak.clipped ? " (clipped)" : "");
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
	int param_err;

	bt_addr_le_to_str(bt_conn_get_dst(conn), addr, sizeof(addr));
	if (err != 0U) {
		LOG_WRN("Connection to %s failed (0x%02x)", addr, err);
		return;
	}
	LOG_INF("Connected to %s", addr);

	param_err = bt_conn_le_param_update(conn, &preferred_conn_param);
	if (param_err != 0) {
		LOG_WRN("Connection parameter request failed (%d)", param_err);
	}
}

static void le_param_updated(struct bt_conn *conn, uint16_t interval, uint16_t latency,
			     uint16_t timeout)
{
	(void)conn;
	LOG_INF("Connection interval %u.%02u ms, latency %u, timeout %u ms",
		interval * 125U / 100U, (interval * 125U) % 100U, latency, timeout * 10U);
}

static void disconnected(struct bt_conn *conn, uint8_t reason)
{
	(void)conn;

	LOG_INF("Disconnected (reason 0x%02x)", reason);
	atomic_clear(&notifications_enabled);
	status_led_set(STATUS_LED_ADVERTISING);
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
	.le_param_updated = le_param_updated,
};

int main(void)
{
	int err = status_led_init();

	if (err != 0) {
		/* Not fatal: the sensor works without its status LED. */
		LOG_WRN("Status LED init failed (%d)", err);
	}

	vibration_init(&vibration, IMU_RATE_HZ, CLIP_THRESHOLD_G);
	err = imu_start(on_accel_sample);
	if (err != 0) {
		/* Do not advertise without a sensor: there is nothing real to send. */
		LOG_ERR("Accelerometer start failed (%d)", err);
		status_led_set(STATUS_LED_ERROR);
		return err;
	}
	k_timer_start(&report_timer, REPORT_INTERVAL, REPORT_INTERVAL);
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

	LOG_INF("Advertising randoSense Packet v1");
	return 0;
}
