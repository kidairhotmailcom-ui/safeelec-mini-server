#!/usr/bin/env bash
set -euo pipefail
set +x

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${SAFE_ELEC_FIRMWARE_BUILD_DIR:-${TMPDIR:-/tmp}/safe-elec-firmware-build/shared}"
API_BASE="${JARVIS_CORE_API_URL:-https://petchnikka-jarvis-core.onrender.com}"
API_BASE="${API_BASE%/}"
UPLOAD_URL="${API_BASE}/api/jarvis/v1/safe-elec/firmware/upload"

if [[ -z "${OWNER_ACCESS_TOKEN:-}" || "${#OWNER_ACCESS_TOKEN}" -lt 32 ]]; then
  echo "ERROR: Central JARVIS owner credential is unavailable in this protected Buildkite step." >&2
  exit 1
fi

if ! command -v buildkite-agent >/dev/null 2>&1; then
  echo "ERROR: device selection must come from the Buildkite central selection step." >&2
  exit 1
fi
TARGET="$(buildkite-agent meta-data get firmware_target)"
case "$TARGET" in
  MASTER|BACKUP|BOTH) ;;
  *)
    echo "ERROR: invalid firmware target selection; choose MASTER, BACKUP, or BOTH." >&2
    exit 1
    ;;
esac
echo "Selected firmware target: $TARGET"

upload_one() {
  local role="$1"
  local device_id="$2"
  local sketch_dir="$3"
  local binary="$4"
  local version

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

  local response_file
  response_file="$(mktemp)"
  trap 'rm -f "$response_file"' RETURN

  echo "Uploading $role firmware ($version, $(wc -c < "$binary") bytes) to JARVIS..."
  curl --fail --silent --show-error \
    --connect-timeout 15 --max-time 180 \
    --request POST \
    --header "Authorization: Bearer ${OWNER_ACCESS_TOKEN}" \
    --header "Content-Type: application/octet-stream" \
    --header "X-Firmware-Version: $version" \
    --header "X-Firmware-Device-Id: $device_id" \
    --header "X-Firmware-Device-Role: $role" \
    --header "X-Buildkite-Build-Number: ${BUILDKITE_BUILD_NUMBER:-unknown}" \
    --header "X-Source-Commit: ${BUILDKITE_COMMIT:-unknown}" \
    --data-binary "@$binary" \
    "$UPLOAD_URL" > "$response_file"

  python3 - "$response_file" "$role" "$device_id" "$version" "$binary" <<'PY'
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
    "audit": payload.get("audit_logged") is True,
}
failed = [key for key, passed in checks.items() if not passed]
if failed:
    raise SystemExit("JARVIS upload response verification failed: " + ", ".join(failed))
print(f"JARVIS_STAGED: {role} {version} sha256={expected_hash} path={payload.get('artifact_path')}")
PY
}

# Keep BACKUP-first ordering when BOTH is selected. Single-device selection
# stages only that device and never uploads the other artifact.
if [[ "$TARGET" == "BACKUP" || "$TARGET" == "BOTH" ]]; then
  upload_one BACKUP SAFE-001-BAK SAFE-ELEC-BACKUP "$BUILD_DIR/SAFE-ELEC-BACKUP.ino.bin"
fi
if [[ "$TARGET" == "MASTER" || "$TARGET" == "BOTH" ]]; then
  upload_one MAIN SAFE-001 SAFE-ELEC-MAIN "$BUILD_DIR/SAFE-ELEC-MAIN.ino.bin"
fi

echo "PASS: selected firmware target(s) uploaded and verified in JARVIS Private Storage."
