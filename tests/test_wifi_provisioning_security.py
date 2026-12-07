from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class WifiProvisioningSecurityTests(unittest.TestCase):
    def test_master_and_backup_use_separate_vault_injected_setup_credentials(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", source)
            self.assertIn('setupApSsid = String("SAFE-ELEC-SETUP-") + String(DEVICE_ID);', source)
            self.assertIn("WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str())", source)
            self.assertIn('wifiPreferences.putString("apkey", setupApPass)', source)

    def test_setup_password_is_never_printed_or_rendered_on_oled(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn('Serial.printf("[WiFi-SETUP] Password:', source)
            self.assertNotIn('drawStr(0,40,setupApPass.c_str())', source)
            self.assertNotIn('drawStr(0, 40, setupApPass.c_str())', source)
            self.assertIn("credentials are never printed or shown on OLED", source)

    def test_build_requires_ephemeral_setup_credentials_and_no_jarvis_storage_stage(self):
        build = (ROOT / "scripts/ci-compile-firmware.sh").read_text(encoding="utf-8")
        pipeline = (ROOT / ".buildkite/pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", build)
        self.assertIn("SAFE_ELEC_MASTER_SETUP_AP_PASSWORD", pipeline)
        self.assertIn("SAFE_ELEC_BACKUP_SETUP_AP_PASSWORD", pipeline)
        self.assertIn('test "${#BUILD_CREDENTIALS[@]}" -eq 8', pipeline)
        self.assertNotIn("Stage both images in JARVIS Private Storage", pipeline)
        self.assertNotIn("scripts/upload-firmware-to-jarvis.sh", pipeline)


if __name__ == "__main__":
    unittest.main()
