# AUTO IoT PRO water-meter sensor profile contract

Additive metadata contract for the existing shared ESP32 MASTER/BACKUP registry.
It does not create a project, device, table, firmware, or OTA route.

Each existing device may declare:
```json
{
  "sensor_profile_ids": {"auto_iot_pro": "water-main-v1"},
  "sensor_profiles": {"auto_iot_pro": {
    "profile_id": "water-main-v1",
    "sensor_type": "water_meter",
    "unit": "L",
    "liters_per_pulse": null
  }}
}
```

The example deliberately leaves `liters_per_pulse` unset. A real calibration
must come from the installed meter specification or a measured calibration.
The profile reports ready only when its ID matches, type is water_meter, unit
is a litre unit, and calibration is finite and positive.

This validates configuration only. It does not claim live readings, a confirmed
GPIO/pulse input, a device firmware protocol, or AUTO IoT OTA support.
