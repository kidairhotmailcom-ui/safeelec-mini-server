#pragma once

// Shared SAFE-ELEC data types.
// Keep these declarations in a header included before Arduino-generated prototypes.

struct TimerSchedule {
  bool enabled;
  int hourOn;
  int minuteOn;
  int hourOff;
  int minuteOff;
  bool activeDays[7];
};

struct DeviceConfig {
  char deviceName[32];
  char customerType[16];
  TimerSchedule timer[6];
  bool autoBackupEnabled;
  int brightnessThreshold;
};

enum RelaySource { SRC_TIMER, SRC_MANUAL, SRC_PIR, SRC_SAFETY, SRC_FAILOVER };

struct AlertMsg {
  char text[200];
  bool urgent;
};
