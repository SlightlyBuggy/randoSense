/*
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>
#include <stdint.h>

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/atomic.h>
#include <zephyr/sys/byteorder.h>
#include <zephyr/sys/util.h>

LOG_MODULE_REGISTER(rando_sense, LOG_LEVEL_INF);

#define BT_UUID_RANDO_SENSE_SERVICE_VAL \
	BT_UUID_128_ENCODE(0x9c4a1000, 0x7b6d, 0x4ec1, 0x9e21, 0x2fb762a80000)
#define BT_UUID_RANDO_SENSE_VIBRATION_VAL \
	BT_UUID_128_ENCODE(0x9c4a1001, 0x7b6d, 0x4ec1, 0x9e21, 0x2fb762a80000)

static struct bt_uuid_128 rando_sense_service_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_SERVICE_VAL);
static struct bt_uuid_128 rando_sense_vibration_uuid =
	BT_UUID_INIT_128(BT_UUID_RANDO_SENSE_VIBRATION_VAL);

static atomic_t notifications_enabled;

static const struct bt_data advertising_data[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, BT_UUID_RANDO_SENSE_SERVICE_VAL),
};

static const struct bt_data scan_response_data[] = {
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME, sizeof(CONFIG_BT_DEVICE_NAME) - 1),
};

static void notification_work_handler(struct k_work *work);
K_WORK_DELAYABLE_DEFINE(notification_work, notification_work_handler);

static void notification_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	(void)attr;

	if ((value & BT_GATT_CCC_NOTIFY) != 0U) {
		LOG_INF("Notifications enabled");
		atomic_set(&notifications_enabled, 1);
		k_work_schedule(&notification_work, K_NO_WAIT);
	} else {
		LOG_INF("Notifications disabled");
		atomic_clear(&notifications_enabled);
		(void)k_work_cancel_delayable(&notification_work);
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
	uint16_t vibration_rms_mg;
	int err;

	(void)work;

	if (atomic_get(&notifications_enabled) == 0) {
		return;
	}

	vibration_rms_mg = 50U + (uint16_t)(sequence % 10U) * 25U;
	sys_put_le16(sequence, &payload[0]);
	sys_put_le16(vibration_rms_mg, &payload[2]);
	sequence++;

	err = bt_gatt_notify(NULL, &rando_sense_service.attrs[2], payload, sizeof(payload));
	if (err != 0) {
		LOG_WRN("Vibration notification failed (%d)", err);
	}

	k_work_schedule(&notification_work, K_MSEC(100));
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
	(void)k_work_cancel_delayable(&notification_work);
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
	int err = bt_enable(NULL);

	if (err != 0) {
		LOG_ERR("Bluetooth initialization failed (%d)", err);
		return err;
	}

	err = start_advertising();
	if (err != 0) {
		LOG_ERR("Failed to start advertising (%d)", err);
		return err;
	}

	LOG_INF("Advertising randoSense vibration test service");
	return 0;
}
