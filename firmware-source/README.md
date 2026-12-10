# SAFE-ELEC firmware source

Canonical source snapshots for the SAFE-ELEC V4.2-R2 MASTER/BACKUP pair. R2 hardens independent Wi-Fi recovery and removes stale GPIO43/44 assumptions from the MASTER USB/UART build guard. The OTA binary drop area remains in `firmware/`; these editable sketches are kept separately here.

## Sketches

- `SAFE-ELEC-MAIN/` — MASTER firmware for `SAFE-001`
- `SAFE-ELEC-BACKUP/` — BACKUP firmware for `SAFE-001-BAK`

Each sketch folder contains its required local headers and a `secrets.example.h`. Copy that example to `secrets.h` in the same folder, then fill in the private device token, Wi-Fi credentials, LINE token, and web login values locally. **Never commit `secrets.h` or real credentials.**

## Build configuration

Use the same ESP32-S3 USB CDC FQBN as the authoritative Buildkite script (`scripts/ci-compile-firmware.sh`):

```text
esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc
```

Buildkite pins Arduino CLI 1.6.0 and ESP32 core 3.3.12. Keep this documentation synchronized with the script; do not substitute a different board target or USB/CDC option without compiling and validating both MASTER and BACKUP.

Required external Arduino libraries: U8g2, OneWire, DallasTemperature, and ArduinoJson 6.x. ESP32 core libraries provide Wi-Fi, HTTP, WebServer, EEPROM, Update, and related APIs.

## Fixed hardware contract — do not change

- MASTER TX → BACKUP RX
- MASTER RX ← BACKUP TX
- GND ↔ GND common
- GPIO0 ↔ GPIO0 direct; **not** through PC817
- RST ↔ RST through PC817
- Relay zones Z1–Z6 map to GPIO11–GPIO16
- Relay polarity: ON = HIGH; OFF = LOW

Do not swap MASTER/BACKUP identities, GPIO assignments, or the wiring contract when building or flashing.

## Safe bring-up

Compile both sketches first. Before flashing, identify the exact board and role on the selected serial port. For initial relay checks, disconnect external loads and test only the relay module; GPIO readback alone does not prove the relay contacts or a connected load operated.
