#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLI_DIR="${TMPDIR:-/tmp}/arduino-cli-safe-elec"
BUILD_DIR="${TMPDIR:-/tmp}/safe-elec-firmware-build"
ESP32_INDEX="https://espressif.github.io/arduino-esp32/package_esp32_index.json"
FQBN="esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc"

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
"$CLI" core install esp32:esp32@3.3.12 --additional-urls "$ESP32_INDEX"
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
  local DEVICE_TOKEN WEB_USER WEB_PASS SETUP_AP_PASSWORD
  local sketch="$ROOT/firmware-source/$folder"
  local secrets="$sketch/secrets.h"
  local build_path="$BUILD_DIR/$folder"
  local artifact_dir="$BUILD_DIR/shared"

  if [ -e "$secrets" ]; then
    echo "Refusing to overwrite existing secrets.h in $folder" >&2
    exit 1
  fi
  # Inject only the role-scoped device identity token fetched ephemerally from JARVIS Vault
  # after Buildkite OIDC validation. Customer Wi-Fi stays in device NVS.
  if [ "$folder" = "SAFE-ELEC-MAIN" ]; then
    CREATED_MAIN_SECRETS=1
    TOKEN_ENV_NAME="SAFE_ELEC_MASTER_DEVICE_TOKEN"
    DEVICE_TOKEN="${SAFE_ELEC_MASTER_DEVICE_TOKEN:-}"
    WEB_USER="${SAFE_ELEC_MASTER_WEB_USER:-}"
    WEB_PASS="${SAFE_ELEC_MASTER_WEB_PASS:-}"
    SETUP_AP_PASSWORD="${SAFE_ELEC_MASTER_SETUP_AP_PASSWORD:-}"
  else
    CREATED_BACKUP_SECRETS=1
    TOKEN_ENV_NAME="SAFE_ELEC_BACKUP_DEVICE_TOKEN"
    DEVICE_TOKEN="${SAFE_ELEC_BACKUP_DEVICE_TOKEN:-}"
    WEB_USER="${SAFE_ELEC_BACKUP_WEB_USER:-}"
    WEB_PASS="${SAFE_ELEC_BACKUP_WEB_PASS:-}"
    SETUP_AP_PASSWORD="${SAFE_ELEC_BACKUP_SETUP_AP_PASSWORD:-}"
  fi
  if [ -z "$DEVICE_TOKEN" ] || [ "${#DEVICE_TOKEN}" -lt 32 ]; then
    echo "Missing or invalid JARVIS Vault credential for $TOKEN_ENV_NAME (expected at least 32 characters)." >&2
    exit 1
  fi
  if [ -z "$WEB_USER" ] || [ -z "$WEB_PASS" ] || [ "${#WEB_PASS}" -lt 32 ]; then
    echo "Missing or invalid JARVIS Vault local web-admin credential for $role." >&2
    exit 1
  fi
  if [ -z "$SETUP_AP_PASSWORD" ] || [ "${#SETUP_AP_PASSWORD}" -lt 24 ]; then
    echo "Missing or invalid JARVIS Vault setup AP credential for $role." >&2
    exit 1
  fi
  export DEVICE_TOKEN WEB_USER WEB_PASS SETUP_AP_PASSWORD

  python3 - "$secrets" <<'PYSECRETS'
import json, os, pathlib, sys
required = {
    "SAFE_ELEC_DEVICE_TOKEN": os.environ.get("DEVICE_TOKEN", ""),
    "SAFE_ELEC_WEB_USER": os.environ.get("WEB_USER", ""),
    "SAFE_ELEC_WEB_PASS": os.environ.get("WEB_PASS", ""),
    "SAFE_ELEC_SETUP_AP_PASSWORD": os.environ.get("SETUP_AP_PASSWORD", ""),
}
missing = [name for name, value in required.items() if not value or value.startswith("REPLACE_WITH_")]
if missing:
    raise SystemExit("Missing JARVIS Vault firmware credentials: " + ", ".join(missing))
if len(required["SAFE_ELEC_DEVICE_TOKEN"]) < 32 or len(required["SAFE_ELEC_WEB_PASS"]) < 32 or len(required["SAFE_ELEC_SETUP_AP_PASSWORD"]) < 24:
    raise SystemExit("SAFE-ELEC device and web-admin credentials must be at least 32 characters")
lines = ["#pragma once"]
for name, value in required.items():
    lines.append(f"#define {name} {json.dumps(value)}")
# Notifications are Gmail-only; retain the existing firmware macro without a LINE credential.
lines.append('#define SAFE_ELEC_LINE_TOKEN ""')
pathlib.Path(sys.argv[1]).write_text("\n".join(lines) + "\n", encoding="utf-8")
PYSECRETS
  mkdir -p "$build_path" "$artifact_dir"
  echo "== Compile $role ($FQBN; IS_MAIN_DEVICE=$role_define) =="
  "$CLI" compile \
    --fqbn "$FQBN" \
    --warnings all \
    --build-path "$build_path" \
    --build-property "compiler.cpp.extra_flags=-DIS_MAIN_DEVICE=$role_define" \
    "$sketch"
  test -s "$build_path/$(basename "$sketch").ino.bin"
  cp "$build_path/$(basename "$sketch").ino.bin" "$artifact_dir/"
  rm -f "$secrets"
}

build_sketch MASTER SAFE-ELEC-MAIN true
build_sketch BACKUP SAFE-ELEC-BACKUP false

echo "PASS: MASTER and BACKUP firmware sketches compiled independently."
