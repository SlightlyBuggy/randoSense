import Toybox.BluetoothLowEnergy;
import Toybox.Lang;
import Toybox.System;
import Toybox.WatchUi;

class BikeSensorBleDelegate extends BluetoothLowEnergy.BleDelegate {
    // A reading older than this is treated as missing, so a silent sensor is
    // not recorded as its last value.
    private const STALE_AFTER_MS = 3000;

    private const SERVICE_UUID = BluetoothLowEnergy.longToUuid(
        0x9c4a10007b6d4ec1L,
        0x9e212fb762a80000L
    );
    private const VIBRATION_CHARACTERISTIC_UUID = BluetoothLowEnergy.longToUuid(
        0x9c4a10017b6d4ec1L,
        0x9e212fb762a80000L
    );

    private var _device as Device?;
    private var _vibrationRmsMg as Numeric?;
    private var _lastSequence as Numeric?;
    private var _lastUpdateMs as Number;
    private var _isRunning as Boolean;

    public function initialize() {
        BleDelegate.initialize();
        _device = null;
        _vibrationRmsMg = null;
        _lastSequence = null;
        _lastUpdateMs = 0;
        _isRunning = false;
    }

    public function registerProfile() as Void {
        BluetoothLowEnergy.registerProfile({
            :uuid => SERVICE_UUID,
            :characteristics => [{
                :uuid => VIBRATION_CHARACTERISTIC_UUID,
                :descriptors => [BluetoothLowEnergy.cccdUuid()]
            }]
        });
    }

    public function start() as Void {
        _isRunning = true;
        BluetoothLowEnergy.setScanState(BluetoothLowEnergy.SCAN_STATE_SCANNING);
    }

    public function stop() as Void {
        _isRunning = false;
        BluetoothLowEnergy.setScanState(BluetoothLowEnergy.SCAN_STATE_OFF);
    }

    public function getVibrationRmsMg() as Numeric? {
        if (_vibrationRmsMg == null || System.getTimer() - _lastUpdateMs > STALE_AFTER_MS) {
            return null;
        }
        return _vibrationRmsMg;
    }

    public function onScanResults(scanResults as Iterator) as Void {
        if (_device != null) {
            return;
        }

        for (var result = scanResults.next(); result != null; result = scanResults.next()) {
            if (result instanceof ScanResult && hasVibrationService(result)) {
                BluetoothLowEnergy.setScanState(BluetoothLowEnergy.SCAN_STATE_OFF);
                _device = BluetoothLowEnergy.pairDevice(result);

                if (_device == null && _isRunning) {
                    BluetoothLowEnergy.setScanState(BluetoothLowEnergy.SCAN_STATE_SCANNING);
                }
                return;
            }
        }
    }

    public function onConnectedStateChanged(device as Device, state as BluetoothLowEnergy.ConnectionState) as Void {
        if (device != _device) {
            return;
        }

        if (state == BluetoothLowEnergy.CONNECTION_STATE_CONNECTED) {
            var service = device.getService(SERVICE_UUID);
            if (service == null) {
                System.println("randoSense vibration service was not discovered");
                return;
            }

            var characteristic = service.getCharacteristic(VIBRATION_CHARACTERISTIC_UUID);
            if (characteristic == null) {
                System.println("randoSense vibration characteristic was not discovered");
                return;
            }

            var cccd = characteristic.getDescriptor(BluetoothLowEnergy.cccdUuid());
            if (cccd == null) {
                System.println("randoSense notification descriptor was not discovered");
                return;
            }

            System.println("randoSense connected; subscribing");
            cccd.requestWrite([0x01, 0x00]b);
        } else if (state == BluetoothLowEnergy.CONNECTION_STATE_DISCONNECTED ||
            state == BluetoothLowEnergy.CONNECTION_STATE_REJECTED) {
            System.println(state == BluetoothLowEnergy.CONNECTION_STATE_REJECTED
                ? "randoSense connection was rejected"
                : "randoSense disconnected");
            // Unpair and scan again rather than relying on the system's
            // reconnect of paired devices, so every connection runs the same
            // scan -> pair -> subscribe path.
            BluetoothLowEnergy.unpairDevice(device);
            _device = null;
            _vibrationRmsMg = null;
            _lastSequence = null;

            if (_isRunning) {
                BluetoothLowEnergy.setScanState(BluetoothLowEnergy.SCAN_STATE_SCANNING);
            }
        }
    }

    public function onDescriptorWrite(descriptor as Descriptor, status as Status) as Void {
        if (BluetoothLowEnergy.cccdUuid().equals(descriptor.getUuid()) &&
            status != BluetoothLowEnergy.STATUS_SUCCESS) {
            System.println("randoSense notification subscription failed");
        }
    }

    public function onCharacteristicChanged(characteristic as Characteristic, value as ByteArray) as Void {
        if (!VIBRATION_CHARACTERISTIC_UUID.equals(characteristic.getUuid()) || value.size() != 4) {
            return;
        }

        var sequence = value.decodeNumber(Lang.NUMBER_FORMAT_UINT16, {});
        if (_lastSequence != null && sequence == _lastSequence) {
            return;
        }

        _lastSequence = sequence;
        _lastUpdateMs = System.getTimer();
        _vibrationRmsMg = value.decodeNumber(Lang.NUMBER_FORMAT_UINT16, {:offset => 2});
        WatchUi.requestUpdate();
    }

    private function hasVibrationService(scanResult as ScanResult) as Boolean {
        var serviceUuids = scanResult.getServiceUuids();
        for (var uuid = serviceUuids.next(); uuid != null; uuid = serviceUuids.next()) {
            if (SERVICE_UUID.equals(uuid)) {
                return true;
            }
        }
        return false;
    }
}
