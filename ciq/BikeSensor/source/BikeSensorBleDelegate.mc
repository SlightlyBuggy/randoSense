import Toybox.BluetoothLowEnergy;
import Toybox.Lang;
import Toybox.System;
import Toybox.WatchUi;

class BikeSensorBleDelegate extends BluetoothLowEnergy.BleDelegate {
    // A reading older than this is treated as missing, so a silent sensor is
    // not recorded as its last value.
    private const STALE_AFTER_MS = 3000;

    // Packet v1 layout and scaling: docs/packet-spec.md.
    private const PACKET_VERSION = 1;
    private const PACKET_SIZE = 12;
    private const FLAG_IMU_OK = 0x02;
    private const FLAG_IMU_CLIPPED = 0x04;
    private const RESERVED_FLAGS = 0xF8;

    private const SERVICE_UUID = BluetoothLowEnergy.longToUuid(
        0x9c4a10007b6d4ec1L,
        0x9e212fb762a80000L
    );
    // Packet v1 characteristic (the retired smoke-test one was 9c4a1001-...).
    private const PACKET_CHARACTERISTIC_UUID = BluetoothLowEnergy.longToUuid(
        0x9c4a10027b6d4ec1L,
        0x9e212fb762a80000L
    );

    private var _device as Device?;
    // Latest packet's readings, or null when the IMU was not sampling.
    private var _reading as SensorReading?;
    private var _lastSequence as Numeric?;
    private var _lastUpdateMs as Number;
    private var _isRunning as Boolean;

    public function initialize() {
        BleDelegate.initialize();
        _device = null;
        _reading = null;
        _lastSequence = null;
        _lastUpdateMs = 0;
        _isRunning = false;
    }

    public function registerProfile() as Void {
        BluetoothLowEnergy.registerProfile({
            :uuid => SERVICE_UUID,
            :characteristics => [{
                :uuid => PACKET_CHARACTERISTIC_UUID,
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

    public function getReading() as SensorReading? {
        if (_reading == null || System.getTimer() - _lastUpdateMs > STALE_AFTER_MS) {
            return null;
        }
        return _reading;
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

            var characteristic = service.getCharacteristic(PACKET_CHARACTERISTIC_UUID);
            if (characteristic == null) {
                System.println("randoSense Packet v1 characteristic was not discovered (old firmware?)");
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
            _reading = null;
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
        if (!PACKET_CHARACTERISTIC_UUID.equals(characteristic.getUuid())) {
            return;
        }
        if (value.size() != PACKET_SIZE) {
            System.println("randoSense packet has " + value.size() + " bytes; ignored");
            return;
        }

        var version = value[0];
        var flags = value[10];
        if (version != PACKET_VERSION || (flags & RESERVED_FLAGS) != 0) {
            System.println("randoSense packet version " + version + ", flags " + flags + "; ignored");
            return;
        }

        var sequence = value[1];
        if (_lastSequence != null && sequence == _lastSequence) {
            return;
        }

        _lastSequence = sequence;
        _lastUpdateMs = System.getTimer();
        if ((flags & FLAG_IMU_OK) == 0) {
            _reading = null;
        } else {
            _reading = new SensorReading(
                sequence,
                decodeUint16(value, 2),
                decodeUint16(value, 4),
                value[11] * 100,
                (flags & FLAG_IMU_CLIPPED) != 0
            );
        }
        WatchUi.requestUpdate();
    }

    private function decodeUint16(value as ByteArray, offset as Number) as Number {
        return value.decodeNumber(Lang.NUMBER_FORMAT_UINT16, {
            :offset => offset,
            :endianness => Lang.ENDIAN_LITTLE
        }) as Number;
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

// One decoded Packet v1 measurement, in the units recorded to FIT.
class SensorReading {
    public var sequence as Number;
    public var vibRmsLowMg as Number;
    public var vibRmsHighMg as Number;
    public var peakAccelMg as Number;
    public var imuClipped as Boolean;

    public function initialize(
        seq as Number,
        lowMg as Number,
        highMg as Number,
        peakMg as Number,
        clipped as Boolean
    ) {
        sequence = seq;
        vibRmsLowMg = lowMg;
        vibRmsHighMg = highMg;
        peakAccelMg = peakMg;
        imuClipped = clipped;
    }
}
