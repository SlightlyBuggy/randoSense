import Toybox.Application;
import Toybox.BluetoothLowEnergy;
import Toybox.Lang;
import Toybox.WatchUi;

class BikeSensorApp extends Application.AppBase {
    private var _bleDelegate as BikeSensorBleDelegate?;

    function initialize() {
        AppBase.initialize();
    }

    // onStart() is called on application start up
    function onStart(state as Dictionary?) as Void {
        var bleDelegate = new BikeSensorBleDelegate();
        _bleDelegate = bleDelegate;
        BluetoothLowEnergy.setDelegate(bleDelegate);
        bleDelegate.registerProfile();
        bleDelegate.start();
    }

    // onStop() is called when your application is exiting
    function onStop(state as Dictionary?) as Void {
        if (_bleDelegate != null) {
            _bleDelegate.stop();
        }
    }

    public function getVibrationRmsMg() as Numeric? {
        if (_bleDelegate == null) {
            return null;
        }
        return _bleDelegate.getVibrationRmsMg();
    }

    // Return the initial view of your application here
    function getInitialView() as [Views] or [Views, InputDelegates] {
        return [ new BikeSensorView() ];
    }

}

function getApp() as BikeSensorApp {
    return Application.getApp() as BikeSensorApp;
}