import pathlib
import re
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
FIRMWARE = ROOT / "firmware-source" / "SAFE-ELEC-MAIN" / "SAFE-ELEC-MAIN.ino"


class MasterWifiRecoveryRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = FIRMWARE.read_text(encoding="utf-8")

    def test_disconnect_event_captures_reason_without_credentials(self):
        self.assertIn("WiFi.onEvent(safeElecWiFiEvent, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);", self.source)
        self.assertIn("info.wifi_sta_disconnected.reason", self.source)
        callback = re.search(
            r"void safeElecWiFiEvent\(WiFiEvent_t event, WiFiEventInfo_t info\)\s*\{(.*?)\n\}",
            self.source,
            re.S,
        )
        self.assertIsNotNone(callback)
        self.assertNotIn("wifiPassRuntime", callback.group(1))
        self.assertNotIn("wifiSsidRuntime", callback.group(1))

    def test_nvs_credentials_are_read_back_before_connecting(self):
        save = self.source.split("void handleWifiSetupSave()", 1)[1].split(
            "void handleWifiSetupStatus()", 1
        )[0]
        self.assertIn('getString("ssid", "")', save)
        self.assertIn('getString("pass", "")', save)
        self.assertIn("savedSsid == ssid && savedPass == pass", save)
        self.assertIn("!readBackOk", save)

    def test_wifi_diagnostic_json_contains_reason_and_event_count(self):
        status = self.source.split("void handleWifiSetupStatus()", 1)[1].split(
            "void wifiProvisioningTick()", 1
        )[0]
        self.assertEqual(status.count("disconnect_reason"), 3)
        self.assertEqual(status.count("disconnect_count"), 3)

    def test_wifi_tick_matches_master_board_ap_shutdown_behavior(self):
        tick = self.source.split("void wifiTick()", 1)[1].split(
            "// ==============================================================", 1
        )[0]
        self.assertIn("if (provisioningApActive)", tick)
        self.assertIn("WiFi.softAPdisconnect(true)", tick)
        self.assertIn('Serial.println("[WiFi-SETUP] Setup AP stopped after site connection")', tick)
        self.assertNotIn("wifiSetupTimedOut && provisioningApActive", tick)
        self.assertNotIn("provisioningApActive && !wifiSetupConnected", tick)

    def test_cloud_http_errors_are_never_marked_success(self):
        status = self.source.split("void sendCloudStatus() {", 1)[1].split(
            "void checkCloudCommand()", 1
        )[0]
        command = self.source.split("void checkCloudCommand() {", 1)[1].split(
            "void applyPendingCommands()", 1
        )[0]
        self.assertIn("cloudResult(false, \"status\")", status)
        self.assertIn("cloudResult(false, \"command\")", command)
        self.assertNotIn("code > 0 && code < 500", status)
        self.assertNotIn("httpCode > 0 && httpCode < 500", command)


if __name__ == "__main__":
    unittest.main()
