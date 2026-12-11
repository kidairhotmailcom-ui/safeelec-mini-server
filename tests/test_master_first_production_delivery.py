import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class MasterFirstProductionDeliveryTests(unittest.TestCase):
    def read(self, path):
        return (ROOT / path).read_text(encoding="utf-8")

    def test_compile_mode_requests_only_master_vault_credentials(self):
        source = self.read("scripts/ci-compile-firmware.sh")
        self.assertIn("production|master-only-test|master-first-production)", source)
        self.assertIn('CREDENTIAL_REQUEST=\'{"device_ids":["SAFE-001"]}\'', source)
        self.assertIn('CREDENTIAL_VALIDATION_MODE="$UPLOAD_MODE"', source)
        self.assertIn('== "production" ]]; then\n  build_sketch BACKUP', source)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE:-production}" == "production"', source)

    def test_upload_mode_stages_master_without_test_header_or_backup(self):
        source = self.read("scripts/upload-firmware-to-jarvis.sh")
        self.assertIn("production|master-only-test|master-first-production)", source)
        self.assertIn('elif [[ "$UPLOAD_MODE" == "master-first-production" ]]; then\n  upload_one MAIN SAFE-001', source)
        self.assertIn("BACKUP is separate and does not gate MASTER", source)

    def test_main_pipeline_builds_and_uploads_only_master(self):
        source = self.read(".buildkite/pipeline.yml")
        self.assertIn('SAFE_ELEC_UPLOAD_MODE="master-first-production" bash scripts/ci-compile-firmware.sh', source)
        self.assertIn('SAFE_ELEC_UPLOAD_MODE="master-first-production" bash scripts/upload-firmware-to-jarvis.sh', source)
        self.assertIn('test ! -e "SAFE-ELEC-BACKUP.ino.bin"', source)
        self.assertNotIn('artifact upload "SAFE-ELEC-BACKUP.ino.bin"', source)
        self.assertIn('artifact upload "SAFE-ELEC-MAIN.ino.bin"', source)

    def test_validator_accepts_master_only_production_and_rejects_backup_fields(self):
        source = self.read("scripts/validate-jarvis-firmware-credentials.py")
        self.assertIn('"master-first-production"', source)
        self.assertIn('master_only = mode in ("master-only-test", "master-first-production")', source)
        self.assertIn("if master_only:", source)
        self.assertIn('data.get("device_ids") != ["SAFE-001"]', source)

    def test_example_does_not_claim_router_credentials_are_compiled(self):
        for path in (
            "firmware-source/SAFE-ELEC-MAIN/secrets.example.h",
            "firmware-source/SAFE-ELEC-BACKUP/secrets.example.h",
        ):
            source = self.read(path)
            self.assertIn("provision each physical", source)
            self.assertIn("NVS", source)
            self.assertNotIn("SAFE_ELEC_WIFI_SSID", source)
            self.assertNotIn("SAFE_ELEC_WIFI_PASS", source)


if __name__ == "__main__":
    unittest.main()
