# SAFE-ELEC firmware source

Canonical source snapshots for the SAFE-ELEC V4.2-R2 MASTER/BACKUP pair. R2 hardens independent Wi-Fi recovery and removes stale GPIO43/44 assumptions from the MASTER USB/UART build guard. The OTA binary drop area remains in `firmware/`; these editable sketches are kept separately here.

## Sketches

- `SAFE-ELEC-MAIN/` — MASTER firmware for `SAFE-001`
- `SAFE-ELEC-BACKUP/` — BACKUP firmware for `SAFE-001-BAK`

## Router Wi-Fi credentials

Router SSID/password are **device-local provisioning data**, not firmware build secrets. The current MASTER and BACKUP sketches do not read `SAFE_ELEC_WIFI_SSID` or `SAFE_ELEC_WIFI_PASS` compile-time macros.

Each board independently:
1. Reads its own saved router SSID/password from NVS namespace `safewifi` (keys `ssid` and `pass`).
2. If credentials are missing or the router connection fails, starts its device-scoped Setup AP: `SAFE-ELEC-SETUP-<DEVICE_ID>`.
3. The owner connects to that AP, opens `http://192.168.4.1/wifi`, and provisions the router SSID/password for that physical board.
4. The firmware saves the credentials to that board's NVS and verifies the saved values before attempting the router connection.
5. Each board reconnects independently and reports its actual DHCP address only after a successful router connection.

MASTER and BACKUP have separate NVS storage. Provisioning one board does not provision the other. Do not put customer router credentials in `secrets.h`, GitHub, Buildkite variables, firmware binaries, or cloud configuration sync.

The Setup AP password is a separate device credential. Trusted Buildkite builds obtain it from JARVIS Vault and inject it into a temporary `secrets.h`; the build removes that file and intermediate compiled objects during cleanup. Do not print or expose the Setup AP password in firmware logs or OLED output. The owner can retrieve the selected board's Setup AP SSID/password from the owner-only Setup Wi-Fi credential panel in JARVIS Command Center after connecting the Owner Token; the lookup is audited and returned with no-store headers.

## Build configuration

PR validation compiles both MASTER and BACKUP with disposable validation credentials and does not access JARVIS Vault or stage firmware. Trusted `main` builds compile, checksum, and stage **MASTER only** in JARVIS Private Storage; BACKUP is a separate later operation and is not a prerequisite for MASTER staging. Staging does not flash a physical device or approve OTA.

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
