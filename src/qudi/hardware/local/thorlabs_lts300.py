"""Thorlabs LTS300C/M translation stage controlled through the Kinesis .NET API.

Requires Windows, Thorlabs Kinesis and pythonnet (``conda install -c conda-forge pythonnet``).
Kinesis converts millimetres to device steps and applies the stage calibration file it has
configured for this serial number. Home the stage in Kinesis, then close Kinesis before
activating this module; only one program can hold the USB connection.

Example:

    lts300:
        module.Class: 'local.thorlabs_lts300.ThorlabsLTS300'
        options:
            serial_number: '45834070'
            kinesis_path: 'C:\\Program Files\\Thorlabs\\Kinesis'
            move_timeout_s: 120
"""

import math
import os
import time
from threading import RLock

from qudi.core.configoption import ConfigOption
from qudi.core.module import Base

_KINESIS_DLLS = (
    'Thorlabs.MotionControl.DeviceManagerCLI.dll',
    'Thorlabs.MotionControl.GenericMotorCLI.dll',
    'Thorlabs.MotionControl.IntegratedStepperMotorsCLI.dll',
)


def _load_kinesis(kinesis_path):
    import clr
    for dll in _KINESIS_DLLS:
        clr.AddReference(os.path.join(kinesis_path, dll))
    from Thorlabs.MotionControl.DeviceManagerCLI import DeviceManagerCLI
    from Thorlabs.MotionControl.IntegratedStepperMotorsCLI import LongTravelStage
    from System import Decimal
    return DeviceManagerCLI, LongTravelStage, Decimal


class ThorlabsLTS300(Base):
    _serial_number = ConfigOption('serial_number', missing='error')
    _kinesis_path = ConfigOption('kinesis_path', 'C:\\Program Files\\Thorlabs\\Kinesis',
                                 missing='nothing')
    _move_timeout_s = ConfigOption('move_timeout_s', 120, missing='nothing')
    _default_travel_mm = (0.0, 300.0)
    _position_tolerance_mm = 0.001

    def on_activate(self):
        timeout = self._move_timeout_s
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('move_timeout_s must be positive and finite.')
        serial_no = str(self._serial_number).strip()
        if not os.path.isdir(self._kinesis_path):
            raise FileNotFoundError(f'Kinesis not found at "{self._kinesis_path}". Install Thorlabs '
                                    'Kinesis or set kinesis_path.')
        manager, stage_class, self._decimal = _load_kinesis(self._kinesis_path)
        manager.BuildDeviceList()
        available = [str(s) for s in manager.GetDeviceList(stage_class.DevicePrefix)]
        if serial_no not in available:
            raise IOError(f'Kinesis cannot find LTS {serial_no} (found {available}). Check USB and '
                          'power, and close the Kinesis application.')

        self._lock = RLock()
        device = stage_class.CreateLongTravelStage(serial_no)
        if device is None:
            raise IOError(f'Device {serial_no} is not a Thorlabs long-travel stage.')
        device.Connect(serial_no)
        try:
            if not device.IsSettingsInitialized():
                device.WaitForSettingsInitialized(10000)
            if not device.IsSettingsInitialized():
                raise TimeoutError('LTS300 settings did not initialize.')
            device.StartPolling(250)
            time.sleep(0.5)
            device.EnableDevice()
            time.sleep(0.5)
            # Loads unit conversion and the calibration configured in Kinesis.
            device.LoadMotorConfiguration(serial_no)
            self._device = device
            self._travel_mm = self._read_travel_limits()
            info = device.GetDeviceInfo()
        except Exception:
            self._disconnect(device)
            raise
        self.log.info('Connected to %s (S/N %s), travel %.3f to %.3f mm, homed: %s.',
                      info.Name, info.SerialNumber, *self._travel_mm, device.Status.IsHomed)

    def on_deactivate(self):
        self._disconnect(self._device)

    def _disconnect(self, device):
        for action in (device.StopPolling, lambda: device.Disconnect(True)):
            try:
                action()
            except Exception:
                self.log.exception('Error while disconnecting the LTS300.')

    def _to_float(self, value):
        if isinstance(value, (int, float)):
            return float(value)
        return float(self._decimal.ToDouble(value))

    def _read_travel_limits(self):
        try:
            limits = self._device.AdvancedMotorLimits
            low = self._to_float(limits.LengthMinimum)
            high = self._to_float(limits.LengthMaximum)
        except Exception:
            self.log.warning('Could not read LTS300 travel limits; using 0 to 300 mm.')
            return self._default_travel_mm
        if not (math.isfinite(low) and math.isfinite(high) and low < high):
            return self._default_travel_mm
        return low, high

    def validate_position(self, position_mm):
        low, high = self._travel_mm
        if (isinstance(position_mm, bool) or not isinstance(position_mm, (int, float))
                or not math.isfinite(position_mm) or not low <= position_mm <= high):
            raise ValueError(f'LTS300 position must be within {low:g} to {high:g} mm, '
                             f'got {position_mm!r}.')
        return float(position_mm)

    def get_position_mm(self):
        with self._lock:
            return self._to_float(self._device.Position)

    def move_to_mm(self, position_mm):
        """Move synchronously to an absolute position in mm, raising on failure."""
        with self._lock:
            self._move_to_mm(position_mm)

    def _move_to_mm(self, position_mm):
        target = self.validate_position(position_mm)
        device = self._device
        if not device.Status.IsHomed:
            raise RuntimeError('Home the LTS300 in Kinesis before starting a scan.')
        if device.IsDeviceBusy:
            raise RuntimeError('The LTS300 is already moving.')
        if abs(self._to_float(device.Position) - target) <= self._position_tolerance_mm:
            return
        try:
            device.MoveTo(self._decimal(target), int(self._move_timeout_s * 1000))
            if not device.Status.IsHomed:
                raise RuntimeError('LTS300 lost its home reference during the move.')
            position = self._to_float(device.Position)
            if abs(position - target) > self._position_tolerance_mm:
                raise RuntimeError(f'LTS300 stopped at {position:.4f} mm instead of {target:.4f} mm.')
        except Exception:
            self.log.exception('LTS300 move failed; requesting a stop.')
            try:
                device.StopImmediate()
            except Exception:
                self.log.exception('Could not stop the LTS300 after a failed move.')
            raise
