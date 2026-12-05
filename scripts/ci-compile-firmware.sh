#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLI_DIR="${TMPDIR:-/tmp}/arduino-cli-safe-elec"
BUILD_DIR="${TMPDIR:-/tmp}/safe-elec-firmware-build"
ESP32_INDEX="https://espressif.github.io/arduino-esp32/package_esp32_index.json"
FQBN="esp32:esp32:esp32s3usbotg:USBMode=hwcdc,PartitionScheme=default"

mkdir -p "$CLI_DIR" "$BUILD_DIR"
if ! command -v curl >/dev/null 2>&1 || ! command -v tar >/dev/null 2>&1; then
  echo "curl and tar are required for the pinned firmware build toolchain" >&2
  exit 1
fi

curl -fsSL https://downloads.arduino.cc/arduino-cli/arduino-cli_latest_Linux_64bit.tar.gz \
  -o "$CLI_DIR/arduino-cli.tar.gz"
tar -xzf "$CLI_DIR/arduino-cli.tar.gz" -C "$CLI_DIR" arduino-cli
CLI="$CLI_DIR/arduino-cli"

"$CLI" version
"$CLI" config init --overwrite
"$CLI" core update-index --additional-urls "$ESP32_INDEX"
"$CLI" core install esp32:esp32@3.3.5 --additional-urls "$ESP32_INDEX"
"$CLI" lib install U8g2
"$CLI" lib install OneWire
"$CLI" lib install DallasTemperature
"$CLI" lib install "ArduinoJson@6.21.5"

CREATED_MAIN_SECRETS=0
CREATED_BACKUP_SECRETS=0
cleanup() {
  if [ "$CREATED_MAIN_SECRETS" -eq 1 ]; then
    rm -f "$ROOT/firmware-source/SAFE-ELEC-MAIN/secrets.h"
  fi
  if [ "$CREATED_BACKUP_SECRETS" -eq 1 ]; then
    rm -f "$ROOT/firmware-source/SAFE-ELEC-BACKUP/secrets.h"
  fi
}
trap cleanup EXIT

build_sketch() {
  local role="$1"
  local folder="$2"
  local role_define="$3"
  local sketch="$ROOT/firmware-source/$folder"
  local secrets="$sketch/secrets.h"
  local build_path="$BUILD_DIR/$role"

  if [ -e "$secrets" ]; then
    echo "Refusing to overwrite existing secrets.h in $folder" >&2
    exit 1
  fi
  cp "$sketch/secrets.example.h" "$secrets"
  if [ "$folder" = "SAFE-ELEC-MAIN" ]; then
    CREATED_MAIN_SECRETS=1
  else
    CREATED_BACKUP_SECRETS=1
  fi
  mkdir -p "$build_path"
  echo "== Compile $role ($FQBN; IS_MAIN_DEVICE=$role_define) =="
  "$CLI" compile \
    --fqbn "$FQBN" \
    --warnings all \
    --build-path "$build_path" \
    --build-property "compiler.cpp.extra_flags=-DIS_MAIN_DEVICE=$role_define" \
    "$sketch"
  test -s "$build_path/$(basename "$sketch").ino.bin"
  rm -f "$secrets"
}

build_sketch MASTER SAFE-ELEC-MAIN true
build_sketch BACKUP SAFE-ELEC-BACKUP false

echo "PASS: MASTER and BACKUP firmware sketches compiled independently."
