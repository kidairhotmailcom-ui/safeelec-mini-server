from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WifiProvisioningSecurityTests(unittest.TestCase):
    def test_master_and_backup_use_device_scoped_setup_passwords(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", source)
            self.assertIn('setupApSsid = String("SAFE-ELEC-SETUP-") + String(DEVICE_ID);', source)
            self.assertIn("WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str())", source)
            self.assertIn('wifiPreferences.putString("apkey", setupApPass)', source)
            self.assertIn("setup credential could not be persisted to NVS", source)
            self.assertIn("void wifiProvisioningTick()", source)
            self.assertIn("WiFi.softAPdisconnect(true)", source)
            self.assertIn("provisioningApActive=false", source)
            self.assertIn("wifiProvisioningTick();", source[source.rfind("void loop()"):])
            self.assertIn("Router connection timed out", source)

    def test_setup_password_is_not_logged_or_shown_on_oled(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn('Serial.printf("[WiFi-SETUP] Password:', source)
            self.assertNotIn("setupApPass.c_str()", source[source.index("void startWifiProvisioningAP()"):source.index("bool authorizeWifiSetup()")].replace("WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str())", ""))

    def test_build_injects_setup_credentials_from_jarvis_and_does_not_stage_private_storage(self):
        script = (ROOT / "scripts/ci-compile-firmware.sh").read_text(encoding="utf-8")
        pipeline = (ROOT / ".buildkite/pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("master_setup_ap_password", script)
        self.assertIn("backup_setup_ap_password", script)
        self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", script)
        self.assertNotIn("Stage BACKUP then MASTER in JARVIS Private Storage", pipeline)
        self.assertNotIn("scripts/upload-firmware-to-jarvis.sh", pipeline)


if __name__ == "__main__":
    unittest.main()
