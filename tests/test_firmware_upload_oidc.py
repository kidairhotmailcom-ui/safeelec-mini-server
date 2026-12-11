import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PIPELINE = (ROOT / ".buildkite" / "pipeline.yml").read_text(encoding="utf-8")
COMPILE = (ROOT / "scripts" / "ci-compile-firmware.sh").read_text(encoding="utf-8")
UPLOAD = (ROOT / "scripts" / "upload-firmware-to-jarvis.sh").read_text(encoding="utf-8")
MAIN_SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")
CREDENTIAL_MIGRATION = (ROOT / "supabase" / "migrations" /
    "20261207000100_safe_elec_jarvis_credential_hash_sync.sql").read_text(encoding="utf-8")


class FirmwareUploadOidcTests(unittest.TestCase):
    def test_each_upload_mints_its_own_one_time_oidc_token(self):
        self.assertIn("buildkite-agent oidc request-token", UPLOAD)
        self.assertIn("ACTIVE_OIDC_TOKEN=", UPLOAD)
        self.assertIn('header = "Authorization: Bearer %s"', UPLOAD)
        self.assertIn('curl --config "$ACTIVE_CURL_CONFIG"', UPLOAD)
        self.assertNotIn("JARVIS_BUILDKITE_OIDC_TOKEN", UPLOAD)
        self.assertIn("trap cleanup_upload EXIT", UPLOAD)
        self.assertIn("unset ACTIVE_OIDC_TOKEN", UPLOAD)
        self.assertIn("ACTIVE_RESPONSE_FILE", UPLOAD)
        self.assertIn("ACTIVE_CURL_CONFIG", UPLOAD)
        self.assertIn('rm -f "$ACTIVE_RESPONSE_FILE"', UPLOAD)
        self.assertIn('"private_artifact_path":', UPLOAD)
        self.assertIn('payload.get("storage_bucket") == "safe-elec-firmware"', UPLOAD)
        self.assertIn('firmware_size_bytes', UPLOAD)
        self.assertIn('"safe-elec-v4-2/{role.lower()}/{version}/"', UPLOAD)

    def test_compile_fetches_credentials_directly_from_jarvis_vault(self):
        validator = (ROOT / "scripts" / "validate-jarvis-firmware-credentials.py").read_text(encoding="utf-8")
        self.assertIn("buildkite-agent oidc request-token", COMPILE)
        self.assertIn('curl --config "$OIDC_CURL_CONFIG"', COMPILE)
        self.assertIn('CLI_DIR="$BUILD_DIR/tooling/arduino-cli"', COMPILE)
        self.assertIn('ARDUINO_CLI_VERSION="1.6.0"', COMPILE)
        self.assertIn('sha256sum --check --status', COMPILE)
        self.assertIn('ARDUINO_CLI_SHA256="321ee249f44c78053234fec0f36101092bc6021bf24939e15e0cc2449c5ed250"', COMPILE)
        self.assertIn('command -v sha256sum', COMPILE)
        self.assertIn('U8g2@2.36.19', COMPILE)
        self.assertIn('OneWire@2.3.8', COMPILE)
        self.assertIn('DallasTemperature@4.0.6', COMPILE)
        self.assertNotIn('--header "Authorization: Bearer ${OIDC_TOKEN}"', COMPILE)
        self.assertIn("/firmware/ci-credentials", COMPILE)
        self.assertIn("validate-jarvis-firmware-credentials.py", COMPILE)
        self.assertIn("credential_authority", validator)
        self.assertIn("jarvis_vault", validator)
        self.assertIn("BUILDKITE_BUILD_ID", COMPILE)
        self.assertIn("PR_ONLY_", COMPILE)
        self.assertNotIn("SAFE_ELEC_MASTER_DEVICE_TOKEN", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_BACKUP_DEVICE_TOKEN", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_MASTER_WEB_USER", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_BACKUP_WEB_USER", COMPILE + PIPELINE)
        # Router Wi-Fi is provisioned independently on each device and stored in its NVS.
        # The production build must not read or embed customer router credentials.
        self.assertNotIn("SAFE_ELEC_WIFI_SSID", COMPILE)
        self.assertNotIn("SAFE_ELEC_WIFI_PASS", COMPILE)
        self.assertNotIn("wifi_ssid_bytes", COMPILE)
        self.assertNotIn("wifi_pass_bytes", COMPILE)
        self.assertIn("Customer router credentials are provisioned on each physical device", COMPILE)
        self.assertIn("stored only in that device's NVS", COMPILE)
        self.assertNotIn("SAFE_ELEC_WIFI_SSID", PIPELINE)
        self.assertNotIn("SAFE_ELEC_WIFI_PASS", PIPELINE)
        self.assertNotIn("OWNER_ACCESS_TOKEN", COMPILE + UPLOAD + PIPELINE)

    def test_buildkite_validates_then_compiles_and_oidc_stages_on_trusted_main(self):
        self.assertIn('key: "python-validation"', PIPELINE)
        self.assertIn('key: "firmware-compile-pr"', PIPELINE)
        self.assertIn('if: build.branch != "main"', PIPELINE)
        self.assertIn('key: "firmware-compile"', PIPELINE)
        self.assertNotIn('key: "firmware-compile-master-only"', PIPELINE)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE="master-first-production" bash scripts/ci-compile-firmware.sh', PIPELINE)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE="master-first-production" bash scripts/upload-firmware-to-jarvis.sh', PIPELINE)
        self.assertIn('cd "$$SAFE_ELEC_FIRMWARE_BUILD_DIR/shared"', PIPELINE)
        self.assertNotIn('buildkite-agent artifact upload "SAFE-ELEC-BACKUP.ino.bin"', PIPELINE)
        self.assertIn('buildkite-agent artifact upload "SAFE-ELEC-MAIN.ino.bin"', PIPELINE)
        self.assertIn('buildkite-agent artifact upload "SHA256SUMS"', PIPELINE)
        trusted_main = PIPELINE.split('label: ":arduino: Compile and stage SAFE-ELEC MASTER first through JARVIS"', 1)[1]
        self.assertIn('test ! -e "SAFE-ELEC-BACKUP.ino.bin"', trusted_main)
        self.assertNotIn('upload_one BACKUP', UPLOAD)
        self.assertIn("mktemp -d", PIPELINE)
        self.assertIn('SAFE_ELEC_FIRMWARE_BUILD_DIR="$$(mktemp -d', PIPELINE)
        self.assertIn("trap", PIPELINE)
        self.assertNotIn("/tmp/safe-elec-firmware-build/shared", PIPELINE)
        self.assertIn('buildkite-agent artifact upload "SAFE-ELEC-MAIN.ino.bin"', PIPELINE)
        self.assertIn("SHA256SUMS", PIPELINE)
        self.assertIn("upload-firmware-to-jarvis.sh", PIPELINE)
        self.assertIn('if: build.pull_request.id == null && build.branch == "main"', PIPELINE)
        self.assertNotIn('key: "jarvis-firmware-upload"', PIPELINE)
        self.assertNotIn("buildkite-agent artifact download", PIPELINE)
        self.assertNotIn("secrets:", PIPELINE)

    def test_upload_requires_trusted_main_commit_identity(self):
        self.assertIn('BUILDKITE_BRANCH', UPLOAD)
        self.assertIn('!= "main"', UPLOAD)
        self.assertIn('BUILDKITE_COMMIT', UPLOAD)
        self.assertIn('[0-9a-fA-F]{40,64}', UPLOAD)
        self.assertNotIn('X-Source-Commit: ${BUILDKITE_COMMIT:-unknown}', UPLOAD)

    def test_master_only_test_mode_remains_separate_from_master_first_production(self):
        self.assertIn("SAFE_ELEC_UPLOAD_MODE", UPLOAD)
        self.assertIn("master-only-test", UPLOAD)
        self.assertIn('UPLOAD_MODE="${SAFE_ELEC_UPLOAD_MODE:-}"', UPLOAD)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE: "master-first-production"', PIPELINE)
        self.assertIn("upload_one BACKUP", UPLOAD)
        self.assertIn("upload_one MAIN", UPLOAD)
        self.assertIn("X-Firmware-Test-Mode: master-only", UPLOAD)
        self.assertIn("upload_one BACKUP", UPLOAD)
        self.assertIn("upload_one MAIN", UPLOAD)
        self.assertIn("no_device_flash", UPLOAD)

    def test_upload_mode_fails_closed_when_not_explicitly_configured(self):
        self.assertIn('UPLOAD_MODE="${SAFE_ELEC_UPLOAD_MODE:-}"', UPLOAD)
        self.assertIn('*) echo "ERROR: SAFE_ELEC_UPLOAD_MODE must be production, master-only-test, or master-first-production.', UPLOAD)

    def test_master_first_production_stages_master_without_backup_and_legacy_production_keeps_backup_first(self):
        mode_start = UPLOAD.rfind('if [[ "$UPLOAD_MODE" == "master-only-test" ]]; then')
        master_first_start = UPLOAD.index('elif [[ "$UPLOAD_MODE" == "master-first-production" ]]; then', mode_start)
        legacy_production_start = UPLOAD.index('\nelse\n  upload_one BACKUP', master_first_start)
        master_test = UPLOAD[mode_start:master_first_start]
        master_first = UPLOAD[master_first_start:legacy_production_start]
        legacy_production = UPLOAD[legacy_production_start:]
        self.assertIn("upload_one MAIN", master_test)
        self.assertNotIn("upload_one BACKUP", master_test)
        self.assertIn("upload_one MAIN", master_first)
        self.assertNotIn("upload_one BACKUP", master_first)
        self.assertLess(legacy_production.index("upload_one BACKUP"), legacy_production.index("upload_one MAIN"))
        self.assertIn("/firmware/ci-upload", UPLOAD)
        self.assertIn("no_device_flash", UPLOAD)

    def test_jarvis_hash_sync_is_the_only_runtime_device_token_authority(self):
        self.assertNotIn("DEVICE_TOKENS_JSON", MAIN_SOURCE)
        self.assertIn("/api/jarvis/v1/device-credentials/sync", MAIN_SOURCE)
        self.assertIn("previous_token_hash", MAIN_SOURCE)
        self.assertIn("previous_token_hash", CREDENTIAL_MIGRATION)


    def test_master_only_build_requests_only_master_vault_credentials_and_skips_backup_compile(self):
        self.assertIn('CREDENTIAL_REQUEST=\'{"device_ids":["SAFE-001"]}\'', COMPILE)
        self.assertIn('CREDENTIAL_VALIDATION_MODE="$UPLOAD_MODE"', COMPILE)
        self.assertIn('build_sketch MASTER SAFE-ELEC-MAIN true', COMPILE)
        self.assertIn('if [[ "$CREDENTIAL_MODE" == "pr" || "${SAFE_ELEC_UPLOAD_MODE:-production}" == "production" ]]; then', COMPILE)
        self.assertIn('test ! -e "$ARTIFACT_DIR/SAFE-ELEC-BACKUP.ino.bin"', COMPILE)
        self.assertIn('"master-first-production"', COMPILE)
        validator = (ROOT / "scripts" / "validate-jarvis-firmware-credentials.py").read_text(encoding="utf-8")
        self.assertIn('master_only = mode in ("master-only-test", "master-first-production")', validator)
        self.assertIn("MASTER-only credential response must not contain BACKUP secrets.", validator)

    def test_main_buildkite_artifact_list_contains_only_master_and_checksums(self):
        self.assertIn('cd "$$SAFE_ELEC_FIRMWARE_BUILD_DIR/shared"', PIPELINE)
        self.assertNotIn('buildkite-agent artifact upload "SAFE-ELEC-BACKUP.ino.bin"', PIPELINE)
        self.assertIn('buildkite-agent artifact upload "SAFE-ELEC-MAIN.ino.bin"', PIPELINE)
        self.assertIn('buildkite-agent artifact upload "SHA256SUMS"', PIPELINE)
        self.assertIn("BUILD_DIR", PIPELINE)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE: "master-first-production"', PIPELINE)


if __name__ == "__main__":
    unittest.main()
