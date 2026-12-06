import Toybox.Activity;
import Toybox.FitContributor;
import Toybox.Lang;
import Toybox.Time;
import Toybox.WatchUi;

class BikeSensorView extends WatchUi.SimpleDataField {
    var speedTestField as FitContributor.Field;

    // Set the label of the data field here.
    function initialize() {
        SimpleDataField.initialize();
        label = "Speed x2";
        speedTestField = createField(
            "randoSense_speed_x2",
            0,
            FitContributor.DATA_TYPE_FLOAT,
            {:mesgType=>FitContributor.MESG_TYPE_RECORD, :units=>"m/s"}
        );
        speedTestField.setData(0.0);
    }

    // The given info object contains all the current workout
    // information. Calculate a value and return it in this method.
    // Note that compute() and onUpdate() are asynchronous, and there is no
    // guarantee that compute() will be called before onUpdate().
    function compute(info as Activity.Info) as Numeric or Duration or String or Null {
        var currentSpeed = info.currentSpeed;
        if (currentSpeed != null) {
            var doubledSpeed = currentSpeed * 2.0;
            speedTestField.setData(doubledSpeed);
            return doubledSpeed;
        }
        return 0.0;
    }

}