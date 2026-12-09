import Toybox.Application;
import Toybox.Activity;
import Toybox.FitContributor;
import Toybox.Lang;
import Toybox.Time;
import Toybox.WatchUi;

class BikeSensorView extends WatchUi.SimpleDataField {
    // FIT's invalid value for uint16. A contributor field repeats its last
    // value until set again, so write this when there is no current reading;
    // FIT readers decode it as missing.
    private const FIT_UINT16_INVALID = 0xFFFF;

    var vibrationRmsField as FitContributor.Field;

    function initialize() {
        SimpleDataField.initialize();
        label = "Vibe RMS mg";
        vibrationRmsField = createField(
            "randoSense_vibration_rms_mg",
            0,
            FitContributor.DATA_TYPE_UINT16,
            {:mesgType=>FitContributor.MESG_TYPE_RECORD, :units=>"mg"}
        );
    }

    function compute(info as Activity.Info) as Numeric or Duration or String or Null {
        var app = Application.getApp() as BikeSensorApp;
        var vibrationRmsMg = app.getVibrationRmsMg();
        if (vibrationRmsMg != null) {
            vibrationRmsField.setData(vibrationRmsMg);
            return vibrationRmsMg;
        }
        vibrationRmsField.setData(FIT_UINT16_INVALID);
        return "--";
    }
}