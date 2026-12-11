# SAFE-ELEC firmware source

Canonical source snapshots for the SAFE-ELEC V4.2-R2 MASTER/BACKUP pair. R2 hardens independent Wi-Fi recovery and removes stale GPIO43/44 assumptions from the MASTER USB/UART build guard. The OTA binary drop area remains in `firmware/`; these editable sketches are kept separately here.

## Sketches

- `SAFE-ELEC-MAIN/` — MASTER firmware for `SAFE-001`
- `SAFE-ELEC-BACKUP/` — BACKUP firmware for `SAFE-001-BAK`

## Router Wi-Fi credentials

The ESP32 does not fetch a Wi-Fi password from the router. It must be provisioned with the router SSID/password. For a local Arduino IDE build, copy each sketch folder's `secrets.example.h` to `secrets.h` in that same folder, then enter the intended router SSID/password in the two `SAFE_ELEC_WIFI_*` macros. Keep the real `secrets.h` files local; `.gitignore` excludes them and they must never be committed.

At boot, each board independently:
1. Reads its saved router SSID/password from its own NVS namespace `safewifi` and tries those credentials first.
2. If NVS is empty, it bootstraps from protected `SAFE_ELEC_WIFI_SSID` / `SAFE_ELEC_WIFI_PASS` build values. If saved NVS credentials fail and the protected values differ, it tries the protected values as a fallback.
3. Saves successfully selected credentials to that board's NVS, connects in Wi-Fi station mode, and obtains its address from the router by DHCP.
4. If the router is unavailable, it keeps the protected `SAFE-ELEC-SETUP-...` access point available and retries the selected router credentials independently. `192.168.4.1` is the device setup AP address, not the router address.

Working per-device NVS credentials take priority, so a customer's device is not silently switched to another router. MASTER and BACKUP each keep their own NVS and run their own reconnect loop.

Buildkite PR validation uses disposable dummy Wi-Fi values only. Trusted production builds require protected router SSID/password environment variables; never add real values to source files, examples, PR descriptions, or build logs.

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
