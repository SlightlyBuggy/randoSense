import Toybox.Application;
import Toybox.Activity;
import Toybox.FitContributor;
import Toybox.Lang;
import Toybox.Time;
import Toybox.WatchUi;

// Records the latest Packet v1 reading in every FIT record message. Field names, types and
// units are defined in docs/packet-spec.md.
class BikeSensorView extends WatchUi.SimpleDataField {
    // FIT invalid values. A contributor field repeats its last value until set
    // again, so write these when there is no current reading; FIT readers
    // decode them as missing.
    private const FIT_UINT16_INVALID = 0xFFFF;
    private const FIT_UINT8_INVALID = 0xFF;

    private var _vibLowField as FitContributor.Field;
    private var _vibHighField as FitContributor.Field;
    private var _peakField as FitContributor.Field;
    private var _clippedField as FitContributor.Field;
    private var _sequenceField as FitContributor.Field;

    function initialize() {
        SimpleDataField.initialize();
        label = "Vibe lo/hi mg";
        _vibLowField = recordField("randoSense_vib_rms_low_mg", 0, FitContributor.DATA_TYPE_UINT16, "mg");
        _vibHighField = recordField("randoSense_vib_rms_high_mg", 1, FitContributor.DATA_TYPE_UINT16, "mg");
        _peakField = recordField("randoSense_peak_accel_mg", 2, FitContributor.DATA_TYPE_UINT16, "mg");
        _clippedField = recordField("randoSense_imu_clipped", 3, FitContributor.DATA_TYPE_UINT8, "");
        _sequenceField = recordField("randoSense_packet_seq", 4, FitContributor.DATA_TYPE_UINT16, "");
    }

    private function recordField(name as String, id as Number, type as FitContributor.DataType, units as String) as FitContributor.Field {
        return createField(name, id, type, {:mesgType => FitContributor.MESG_TYPE_RECORD, :units => units});
    }

    function compute(info as Activity.Info) as Numeric or Duration or String or Null {
        var app = Application.getApp() as BikeSensorApp;
        var reading = app.getReading();
        if (reading == null) {
            _vibLowField.setData(FIT_UINT16_INVALID);
            _vibHighField.setData(FIT_UINT16_INVALID);
            _peakField.setData(FIT_UINT16_INVALID);
            _clippedField.setData(FIT_UINT8_INVALID);
            _sequenceField.setData(FIT_UINT16_INVALID);
            return "--";
        }

        _vibLowField.setData(reading.vibRmsLowMg);
        _vibHighField.setData(reading.vibRmsHighMg);
        _peakField.setData(reading.peakAccelMg);
        _clippedField.setData(reading.imuClipped ? 1 : 0);
        _sequenceField.setData(reading.sequence);
        return reading.vibRmsLowMg + "/" + reading.vibRmsHighMg;
    }
}
