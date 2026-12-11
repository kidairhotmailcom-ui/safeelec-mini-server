#!/usr/bin/env bash
set -euo pipefail
set +x
umask 077

ACTIVE_OIDC_TOKEN=""
ACTIVE_RESPONSE_FILE=""
ACTIVE_CURL_CONFIG=""
cleanup_upload() {
  unset ACTIVE_OIDC_TOKEN
  if [[ -n "$ACTIVE_RESPONSE_FILE" ]]; then
    rm -f "$ACTIVE_RESPONSE_FILE"
  fi
  if [[ -n "$ACTIVE_CURL_CONFIG" ]]; then
    rm -f "$ACTIVE_CURL_CONFIG"
  fi
}
trap cleanup_upload EXIT
trap 'cleanup_upload; exit 1' HUP INT TERM

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_ROOT="${SAFE_ELEC_FIRMWARE_BUILD_DIR:-${TMPDIR:-/tmp}/safe-elec-firmware-build}"
BUILD_DIR="$BUILD_ROOT/shared"
API_BASE="${JARVIS_CORE_API_URL:-https://petchnikka-jarvis-core.onrender.com}"
API_BASE="${API_BASE%/}"
UPLOAD_URL="${API_BASE}/api/jarvis/v1/safe-elec/firmware/ci-upload"

if [[ "${BUILDKITE_BRANCH:-}" != "main" ]]; then
  echo "ERROR: JARVIS firmware staging is allowed only from the trusted main branch." >&2
  exit 1
fi
if [[ ! "${BUILDKITE_COMMIT:-}" =~ ^[0-9a-fA-F]{40,64}$ ]]; then
  echo "ERROR: Buildkite did not provide an exact commit SHA for firmware staging." >&2
  exit 1
fi

UPLOAD_MODE="${SAFE_ELEC_UPLOAD_MODE:-}"
case "$UPLOAD_MODE" in
  production|master-only-test|master-first-production) ;;
  *) echo "ERROR: SAFE_ELEC_UPLOAD_MODE must be production, master-only-test, or master-first-production." >&2; exit 1 ;;
esac
if [[ "$UPLOAD_MODE" == "master-only-test" && ( "${BUILDKITE_BRANCH:-}" != "main" || -n "${BUILDKITE_PULL_REQUEST:-}" && "${BUILDKITE_PULL_REQUEST}" != "false" ) ]]; then
  echo "ERROR: MASTER-only test uploads are allowed only from a trusted main build." >&2
  exit 1
fi
if [[ "$UPLOAD_MODE" == "master-only-test" ]]; then
  echo "JARVIS target policy: explicit MASTER-only TEST upload; BACKUP is not staged or authorized."
elif [[ "$UPLOAD_MODE" == "master-first-production" ]]; then
  echo "JARVIS target policy: MASTER-first PRODUCTION staging; BACKUP is separate and does not gate MASTER."
else
  echo "JARVIS target policy: stage BACKUP then MASTER; device approval is performed in JARVIS Command Center."
fi

upload_one() {
  local role="$1"
  local device_id="$2"
  local sketch_dir="$3"
  local binary="$4"
  local test_mode="${5:-false}"
  local version
  local -a curl_args=()

  if [[ ! -s "$binary" ]]; then
    echo "ERROR: compiled firmware binary missing or empty: $binary" >&2
    exit 1
  fi

  version="$(python3 - "$ROOT/firmware-source/$sketch_dir/$sketch_dir.ino" "$role" <<'PY'
import pathlib, re, sys
source = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
role = sys.argv[2]
match = re.search(r'"(V[0-9]+(?:\.[0-9]+)*-R[0-9]+-' + re.escape(role) + r')"', source)
if not match:
    raise SystemExit(f"Could not determine {role} firmware version from source")
print(match.group(1))
PY
)"

  ACTIVE_RESPONSE_FILE="$(mktemp "${TMPDIR:-/tmp}/safe-elec-jarvis-response.XXXXXX")"

  # Each POST consumes a one-time JARVIS OIDC identity; BACKUP and MAIN must use distinct tokens.
  ACTIVE_OIDC_TOKEN="$(buildkite-agent oidc request-token --audience "https://petchnikka-jarvis-core.onrender.com/api/jarvis/v1/safe-elec/buildkite" --lifetime 300)"
  if [[ "${#ACTIVE_OIDC_TOKEN}" -lt 100 ]]; then
    echo "ERROR: Buildkite did not return a valid JARVIS OIDC token for $role upload." >&2
    return 1
  fi
  ACTIVE_CURL_CONFIG="$(mktemp "${TMPDIR:-/tmp}/safe-elec-jarvis-curl.XXXXXX")"
  printf 'header = "Authorization: Bearer %s"\n' "$ACTIVE_OIDC_TOKEN" > "$ACTIVE_CURL_CONFIG"
  chmod 600 "$ACTIVE_CURL_CONFIG"
  echo "Uploading $role firmware ($version, $(wc -c < "$binary") bytes) to JARVIS..."
  curl_args=(
    --fail --silent --show-error
    --connect-timeout 15 --max-time 180
    --request POST
    --header "Content-Type: application/octet-stream"
    --header "X-Firmware-Version: $version"
    --header "X-Firmware-Device-Id: $device_id"
    --header "X-Firmware-Device-Role: $role"
    --header "X-Buildkite-Build-Number: ${BUILDKITE_BUILD_NUMBER:-unknown}"
    --header "X-Source-Commit: ${BUILDKITE_COMMIT}"
    --data-binary "@$binary"
    "$UPLOAD_URL"
  )
  if [[ "$test_mode" == "true" ]]; then
    curl_args+=(--header "X-Firmware-Test-Mode: master-only")
  fi
  curl --config "$ACTIVE_CURL_CONFIG" "${curl_args[@]}" > "$ACTIVE_RESPONSE_FILE"
  unset ACTIVE_OIDC_TOKEN
  ACTIVE_OIDC_TOKEN=""
  rm -f "$ACTIVE_CURL_CONFIG"
  ACTIVE_CURL_CONFIG=""

  python3 - "$ACTIVE_RESPONSE_FILE" "$role" "$device_id" "$version" "$binary" <<'PY'
import hashlib, json, pathlib, sys
response_path, role, device_id, version, binary_path = sys.argv[1:]
payload = json.loads(pathlib.Path(response_path).read_text(encoding="utf-8"))
expected_hash = hashlib.sha256(pathlib.Path(binary_path).read_bytes()).hexdigest()
checks = {
    "ok": payload.get("ok") is True,
    "device_id": payload.get("device_id") == device_id,
    "device_role": payload.get("device_role") == role,
    "firmware_version": payload.get("firmware_version") == version,
    "sha256": payload.get("firmware_sha256") == expected_hash,
    "private_storage": payload.get("storage_private") is True,
    "storage_bucket": payload.get("storage_bucket") == "safe-elec-firmware",
    "firmware_size_bytes": payload.get("firmware_size_bytes") == pathlib.Path(binary_path).stat().st_size,
    "audit": payload.get("audit_logged") is True,
    "no_device_flash": payload.get("no_device_flash") is True,
    "private_artifact_path": (
        isinstance(payload.get("artifact_path"), str)
        and payload.get("artifact_path").startswith(f"safe-elec-v4-2/{role.lower()}/{version}/")
        and payload.get("artifact_path").endswith(".bin")
        and ".." not in payload.get("artifact_path")
        and "\\" not in payload.get("artifact_path")
    ),
}
failed = [key for key, passed in checks.items() if not passed]
if failed:
    raise SystemExit("JARVIS upload response verification failed: " + ", ".join(failed))
print(f"JARVIS_STAGED: {role} {version} sha256={expected_hash} path={payload.get('artifact_path')}")
PY
  rm -f "$ACTIVE_RESPONSE_FILE"
  ACTIVE_RESPONSE_FILE=""
}

# Production preserves BACKUP-first staging. The separate test mode is explicit,
# MASTER-only, and still requires the JARVIS server-side test flag plus owner approval.
if [[ "$UPLOAD_MODE" == "master-only-test" ]]; then
  upload_one MAIN SAFE-001 SAFE-ELEC-MAIN "$BUILD_DIR/SAFE-ELEC-MAIN.ino.bin" true
  echo "PASS: MASTER-only test firmware staged in JARVIS Private Storage; no device was flashed."
elif [[ "$UPLOAD_MODE" == "master-first-production" ]]; then
  upload_one MAIN SAFE-001 SAFE-ELEC-MAIN "$BUILD_DIR/SAFE-ELEC-MAIN.ino.bin"
  echo "PASS: MASTER production firmware staged independently in JARVIS Private Storage; BACKUP was not required and no device was flashed."
else
  upload_one BACKUP SAFE-001-BAK SAFE-ELEC-BACKUP "$BUILD_DIR/SAFE-ELEC-BACKUP.ino.bin"
  upload_one MAIN SAFE-001 SAFE-ELEC-MAIN "$BUILD_DIR/SAFE-ELEC-MAIN.ino.bin"
  echo "PASS: BACKUP and MASTER firmware images uploaded to JARVIS Private Storage; no device was flashed."
fi
