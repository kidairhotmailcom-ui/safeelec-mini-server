import pathlib
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PIPELINE = (ROOT / ".buildkite" / "pipeline.yml").read_text(encoding="utf-8")
UPLOAD = (ROOT / "scripts" / "upload-firmware-to-jarvis.sh").read_text(encoding="utf-8")


class FirmwareUploadOidcTests(unittest.TestCase):
    def test_each_upload_mints_its_own_one_time_oidc_token(self):
        self.assertIn("buildkite-agent oidc request-token", UPLOAD)
        self.assertIn("oidc_token=", UPLOAD)
        self.assertIn('Authorization: Bearer ${oidc_token}', UPLOAD)
        self.assertNotIn("JARVIS_BUILDKITE_OIDC_TOKEN", UPLOAD)

    def test_buildkite_does_not_store_owner_or_device_tokens_as_secrets(self):
        self.assertNotIn("OWNER_ACCESS_TOKEN", PIPELINE)
        self.assertNotIn("secrets:", PIPELINE)
        self.assertIn("ci-credentials", PIPELINE)
        self.assertIn("master_web_password", PIPELINE)
        self.assertIn("backup_web_password", PIPELINE)
        self.assertNotIn("SAFE_ELEC_WIFI_SSID", PIPELINE)
        self.assertNotIn("SAFE_ELEC_WIFI_PASS", PIPELINE)

    def test_backup_is_staged_before_master(self):
        self.assertLess(UPLOAD.index("upload_one BACKUP"), UPLOAD.index("upload_one MAIN"))
        self.assertIn("/firmware/ci-upload", UPLOAD)


if __name__ == "__main__":
    unittest.main()
