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
        self.assertIn("oidc_token=", UPLOAD)
        self.assertIn('Authorization: Bearer ${oidc_token}', UPLOAD)
        self.assertNotIn("JARVIS_BUILDKITE_OIDC_TOKEN", UPLOAD)

    def test_compile_fetches_credentials_directly_from_jarvis_vault(self):
        validator = (ROOT / "scripts" / "validate-jarvis-firmware-credentials.py").read_text(encoding="utf-8")
        self.assertIn("buildkite-agent oidc request-token", COMPILE)
        self.assertIn("/firmware/ci-credentials", COMPILE)
        self.assertIn("validate-jarvis-firmware-credentials.py", COMPILE)
        self.assertIn("credential_authority", validator)
        self.assertIn("jarvis_vault", validator)
        self.assertIn("BUILDKITE_PULL_REQUEST", COMPILE)
        self.assertIn("PR_ONLY_", COMPILE)
        self.assertNotIn("SAFE_ELEC_MASTER_DEVICE_TOKEN", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_BACKUP_DEVICE_TOKEN", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_MASTER_WEB_USER", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_BACKUP_WEB_USER", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_WIFI_SSID", COMPILE + PIPELINE)
        self.assertNotIn("SAFE_ELEC_WIFI_PASS", COMPILE + PIPELINE)
        self.assertNotIn("OWNER_ACCESS_TOKEN", COMPILE + UPLOAD + PIPELINE)

    def test_buildkite_validates_compiles_and_keeps_artifacts_without_private_storage_staging(self):
        self.assertIn('key: "python-validation"', PIPELINE)
        self.assertIn('key: "firmware-compile-pr"', PIPELINE)
        self.assertIn('key: "firmware-compile"', PIPELINE)
        self.assertIn("buildkite-agent artifact upload", PIPELINE)
        self.assertIn("SHA256SUMS", PIPELINE)
        self.assertNotIn('key: "jarvis-firmware-upload"', PIPELINE)
        self.assertNotIn("upload-firmware-to-jarvis.sh", PIPELINE)
        self.assertNotIn("secrets:", PIPELINE)

    def test_backup_is_staged_before_master_and_never_flashed_by_ci(self):
        self.assertLess(UPLOAD.index("upload_one BACKUP"), UPLOAD.index("upload_one MAIN"))
        self.assertIn("/firmware/ci-upload", UPLOAD)
        self.assertIn("no_device_flash", UPLOAD)

    def test_jarvis_hash_sync_is_the_only_runtime_device_token_authority(self):
        self.assertNotIn("DEVICE_TOKENS_JSON", MAIN_SOURCE)
        self.assertIn("/api/jarvis/v1/device-credentials/sync", MAIN_SOURCE)
        self.assertIn("previous_token_hash", MAIN_SOURCE)
        self.assertIn("previous_token_hash", CREDENTIAL_MIGRATION)


if __name__ == "__main__":
    unittest.main()
