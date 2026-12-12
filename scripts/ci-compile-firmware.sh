#!/usr/bin/env bash
set -euo pipefail
set +x
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${SAFE_ELEC_FIRMWARE_BUILD_DIR:-${TMPDIR:-/tmp}/safe-elec-firmware-build}"
CLI_DIR="$BUILD_DIR/tooling/arduino-cli"
ARTIFACT_DIR="$BUILD_DIR/shared"
CREDENTIALS_FILE=""
OIDC_CURL_CONFIG=""
ESP32_INDEX="https://espressif.github.io/arduino-esp32/package_esp32_index.json"
FQBN="esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc"
ARDUINO_CLI_VERSION="1.6.0"
ARDUINO_CLI_SHA256="321ee249f44c78053234fec0f36101092bc6021bf24939e15e0cc2449c5ed250"
JARVIS_BASE="https://petchnikka-jarvis-core.onrender.com"
JARVIS_AUDIENCE="$JARVIS_BASE/api/jarvis/v1/safe-elec/buildkite"
JARVIS_CREDENTIALS_URL="$JARVIS_BASE/api/jarvis/v1/safe-elec/firmware/ci-credentials"

mkdir -p "$CLI_DIR" "$BUILD_DIR" "$ARTIFACT_DIR"
# Prevent stale artifacts from a previous production/dual-device build leaking into a MASTER-only run.
rm -f "$ARTIFACT_DIR"/SAFE-ELEC-MAIN.ino.bin "$ARTIFACT_DIR"/SAFE-ELEC-BACKUP.ino.bin "$ARTIFACT_DIR"/SHA256SUMS
if ! command -v curl >/dev/null 2>&1 || ! command -v tar >/dev/null 2>&1 || ! command -v sha256sum >/dev/null 2>&1; then
  echo "curl, tar, and sha256sum are required for the pinned firmware build toolchain" >&2
  exit 1
fi

CREATED_MAIN_SECRETS=0
CREATED_BACKUP_SECRETS=0
cleanup() {
  # Never leave Vault-derived headers, JSON credentials, or compiled object/ELF
  # files behind, including when Arduino compilation fails midway.
  if [ "$CREATED_MAIN_SECRETS" -eq 1 ]; then
    rm -f "$ROOT/firmware-source/SAFE-ELEC-MAIN/secrets.h"
  fi
  if [ "$CREATED_BACKUP_SECRETS" -eq 1 ]; then
    rm -f "$ROOT/firmware-source/SAFE-ELEC-BACKUP/secrets.h"
  fi
  rm -rf "$BUILD_DIR/SAFE-ELEC-MAIN" "$BUILD_DIR/SAFE-ELEC-BACKUP"
  if [ -n "$CREDENTIALS_FILE" ]; then
    rm -f "$CREDENTIALS_FILE"
  fi
  if [ -n "$OIDC_CURL_CONFIG" ]; then
    rm -f "$OIDC_CURL_CONFIG"
  fi
  unset OIDC_TOKEN
}
trap cleanup EXIT

# A PR compile proves source compatibility only; it never receives production credentials.
if [[ -n "${BUILDKITE_BRANCH:-}" && "${BUILDKITE_BRANCH}" != "main" && -n "${BUILDKITE_BUILD_ID:-}" ]]; then
  # Non-main Buildkite branch builds are compile-only and use disposable credentials.
  CREDENTIAL_MODE="pr"
elif [[ "${BUILDKITE_BRANCH:-}" == "main" ]]; then
  CREDENTIAL_MODE="jarvis"
  UPLOAD_MODE="${SAFE_ELEC_UPLOAD_MODE:-}"
  case "$UPLOAD_MODE" in
    production|master-only-test|master-first-production) ;;
    *) echo "SAFE_ELEC_UPLOAD_MODE must be explicitly set on trusted main builds." >&2; exit 1 ;;
  esac
  CREDENTIAL_REQUEST='{}'
  CREDENTIAL_VALIDATION_MODE="production"
  if [[ "$UPLOAD_MODE" == "master-only-test" || "$UPLOAD_MODE" == "master-first-production" ]]; then
    CREDENTIAL_REQUEST='{"device_ids":["SAFE-001"]}'
    CREDENTIAL_VALIDATION_MODE="$UPLOAD_MODE"
  fi
  if ! command -v buildkite-agent >/dev/null 2>&1; then
    echo "Buildkite agent is required to obtain a JARVIS OIDC identity." >&2
    exit 1
  fi
  CREDENTIALS_FILE="$(mktemp "$BUILD_DIR/jarvis-credentials.XXXXXX")"
  OIDC_TOKEN="$(buildkite-agent oidc request-token --audience "$JARVIS_AUDIENCE" --lifetime 300)"
  if [[ "${#OIDC_TOKEN}" -lt 100 ]]; then
    unset OIDC_TOKEN
    echo "Buildkite did not issue a valid short-lived JARVIS OIDC identity." >&2
    exit 1
  fi
  OIDC_CURL_CONFIG="$(mktemp "$BUILD_DIR/jarvis-oidc-curl.XXXXXX")"
  printf 'header = "Authorization: Bearer %s"\n' "$OIDC_TOKEN" > "$OIDC_CURL_CONFIG"
  chmod 600 "$OIDC_CURL_CONFIG"
  if ! curl --config "$OIDC_CURL_CONFIG" --fail --silent --show-error --connect-timeout 15 --max-time 45 \
    --request POST \
    --header "Content-Type: application/json" \
    --data "$CREDENTIAL_REQUEST" \
    "$JARVIS_CREDENTIALS_URL" > "$CREDENTIALS_FILE"; then
    unset OIDC_TOKEN
    echo "JARVIS Vault credential request failed; firmware compilation stopped." >&2
    exit 1
  fi
  unset OIDC_TOKEN
  rm -f "$OIDC_CURL_CONFIG"
  OIDC_CURL_CONFIG=""
  python3 "$ROOT/scripts/validate-jarvis-firmware-credentials.py" "$CREDENTIALS_FILE" "$CREDENTIAL_VALIDATION_MODE"
else
  echo "Refusing firmware compilation outside a Buildkite PR validation or trusted main build." >&2
  exit 1
fi

CLI_ARCHIVE="$CLI_DIR/arduino-cli_${ARDUINO_CLI_VERSION}_Linux_64bit.tar.gz"
curl -fsSL "https://downloads.arduino.cc/arduino-cli/arduino-cli_${ARDUINO_CLI_VERSION}_Linux_64bit.tar.gz" \
  -o "$CLI_ARCHIVE"
printf '%s  %s\n' "$ARDUINO_CLI_SHA256" "$CLI_ARCHIVE" | sha256sum --check --status
tar -xzf "$CLI_ARCHIVE" -C "$CLI_DIR" arduino-cli
CLI="$CLI_DIR/arduino-cli"

echo "== Stage 1/8: verify Arduino CLI =="
"$CLI" version
echo "== Stage 2/8: initialize Arduino CLI config =="
"$CLI" config init --overwrite
echo "== Stage 3/8: update ESP32 package index =="
"$CLI" core update-index --additional-urls "$ESP32_INDEX"
echo "== Stage 4/8: install ESP32 core 3.3.12 =="
"$CLI" core install esp32:esp32@3.3.12 --additional-urls "$ESP32_INDEX"
echo "== Stage 5/8: install U8g2 2.36.19 =="
"$CLI" lib install "U8g2@2.36.19"
echo "== Stage 6/8: install OneWire 2.3.8 =="
"$CLI" lib install "OneWire@2.3.8"
echo "== Stage 7/8: install DallasTemperature 4.0.6 =="
"$CLI" lib install "DallasTemperature@4.0.6"
echo "== Stage 8/8: install ArduinoJson 6.21.5 =="
"$CLI" lib install "ArduinoJson@6.21.5"
echo "== Toolchain setup complete; next stage is firmware preparation =="

write_secrets_header() {
  local role="$1"
  local secrets="$2"
  python3 - "$secrets" "$role" "$CREDENTIAL_MODE" "${CREDENTIALS_FILE:-}" <<'PYSECRETS'
import json, os, pathlib, sys
target, role, mode, credentials_path = sys.argv[1:]
if mode == "pr":
    # Compile-only dummy values; they are never accepted by the production device registry.
    suffix = role.lower()
    values = {
        "SAFE_ELEC_DEVICE_TOKEN": ("PR_ONLY_" + suffix + "_device_token_").ljust(48, "x"),
        "SAFE_ELEC_WEB_USER": "pr-validation",
        "SAFE_ELEC_WEB_PASS": ("PR_ONLY_" + suffix + "_web_password_").ljust(48, "y"),
        "SAFE_ELEC_SETUP_AP_PASSWORD": ("PR_ONLY_" + suffix + "_setup_ap_").ljust(32, "z"),
    }
else:
    data = json.loads(pathlib.Path(credentials_path).read_text(encoding="utf-8"))
    prefix = role.lower()
    # Customer router credentials are provisioned on each physical device
    # after flashing and stored only in that device's NVS. Never read them
    # from Buildkite or embed them in production firmware.
    values = {
        "SAFE_ELEC_DEVICE_TOKEN": data[prefix + "_device_token"],
        "SAFE_ELEC_WEB_USER": data[prefix + "_web_user"],
        "SAFE_ELEC_WEB_PASS": data[prefix + "_web_password"],
        "SAFE_ELEC_SETUP_AP_PASSWORD": data[prefix + "_setup_ap_password"],
    }
if any(not isinstance(value, str) or not value or value.startswith("REPLACE_WITH_")
       for value in values.values()):
    raise SystemExit("JARVIS Vault returned incomplete compile credentials")
if len(values["SAFE_ELEC_DEVICE_TOKEN"]) < 32 or len(values["SAFE_ELEC_WEB_PASS"]) < 32 or len(values["SAFE_ELEC_SETUP_AP_PASSWORD"]) < 24:
    raise SystemExit("JARVIS compile credentials do not meet minimum strength")
lines = ["#pragma once"]
for name, value in values.items():
    lines.append(f"#define {name} {json.dumps(value)}")
lines.append('#define SAFE_ELEC_LINE_TOKEN ""')
path = pathlib.Path(target)
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
os.chmod(path, 0o600)
PYSECRETS
}

build_sketch() {
  local role="$1"
  local folder="$2"
  local role_define="$3"
  local sketch="$ROOT/firmware-source/$folder"
  local secrets="$sketch/secrets.h"
  local build_path="$BUILD_DIR/$folder"
  if [ -e "$secrets" ]; then
    echo "Refusing to overwrite existing secrets.h in $folder" >&2
    exit 1
  fi
  printf '== Prepare %s compile credentials header (mode=%s) ==\n' "$role" "$CREDENTIAL_MODE"
  if [ "$folder" = "SAFE-ELEC-MAIN" ]; then
    CREATED_MAIN_SECRETS=1
  else
    CREATED_BACKUP_SECRETS=1
  fi
  write_secrets_header "$role" "$secrets"
  echo "== Prepared $role compile credentials header (values hidden) =="
  mkdir -p "$build_path"
  echo "== Compile $role ($FQBN; IS_MAIN_DEVICE=$role_define) =="
  echo "== Compiler diagnostics enabled for $role =="
  "$CLI" compile \
    --verbose \
    --fqbn "$FQBN" \
    --warnings all \
    --build-path "$build_path" \
    --build-property "compiler.cpp.extra_flags=-DIS_MAIN_DEVICE=$role_define" \
    "$sketch"
  local binary="$build_path/$(basename "$sketch").ino.bin"
  test -s "$binary"
  cp "$binary" "$ARTIFACT_DIR/"
  rm -f "$secrets"
  # Intermediate object/ELF files also contain compiled credential material.
  rm -rf "$build_path"
  if [ "$folder" = "SAFE-ELEC-MAIN" ]; then
    CREATED_MAIN_SECRETS=0
  else
    CREATED_BACKUP_SECRETS=0
  fi
}

build_sketch MASTER SAFE-ELEC-MAIN true
if [[ "$CREDENTIAL_MODE" == "pr" || "${SAFE_ELEC_UPLOAD_MODE:-production}" == "production" ]]; then
  build_sketch BACKUP SAFE-ELEC-BACKUP false
fi

test -s "$ARTIFACT_DIR/SAFE-ELEC-MAIN.ino.bin"
if [[ "$CREDENTIAL_MODE" == "pr" || "${SAFE_ELEC_UPLOAD_MODE:-production}" == "production" ]]; then
  test -s "$ARTIFACT_DIR/SAFE-ELEC-BACKUP.ino.bin"
  echo "PASS: MASTER and BACKUP firmware sketches compiled independently using ${CREDENTIAL_MODE} credentials."
else
  test ! -e "$ARTIFACT_DIR/SAFE-ELEC-BACKUP.ino.bin"
  echo "PASS: MASTER-only firmware compiled using JARVIS Vault credentials; BACKUP credentials and firmware were not accessed."
fi
