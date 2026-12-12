from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino").read_text(encoding="utf-8")
BACKUP = (ROOT / "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino").read_text(encoding="utf-8")


class MasterBackupWifiTransferTests(unittest.TestCase):
    def test_master_sends_runtime_credentials_until_backup_persist_ack(self):
        sender = MAIN.split("void sendHeartbeat() {", 1)[1].split("void checkHeartbeat() {", 1)[0]
        self.assertIn('wifiDoc["ssid"] = wifiSsidRuntime;', sender)
        self.assertIn('wifiDoc["pass"] = wifiPassRuntime;', sender)
        self.assertIn('InterboardUart.print("WIFI:");', sender)
        self.assertIn('line == "WIFI:ACK"', sender)
        self.assertIn("wifiCredentialsAcked = true;", sender)
        self.assertIn("values hidden", sender)
        self.assertNotIn('Serial.printf("[WiFi-LINK].*wifiPassRuntime', sender)

    def test_backup_validates_persists_and_queues_nonblocking_connect(self):
        receiver = BACKUP.split("void checkHeartbeat() {", 1)[1].split("void switchToBackup() {", 1)[0]
        self.assertIn('interboardRxLine.startsWith("WIFI:")', receiver)
        self.assertIn("saveWifiCredentialsToNvs(incomingSsid, incomingPass)", receiver)
        self.assertIn("loadWifiCredentials()", receiver)
        self.assertIn('InterboardUart.print("WIFI:ACK\\n");', receiver)
        self.assertIn("interboardWifiConnectPending = true;", receiver)
        wifi_tick = BACKUP.split("void wifiTick() {", 1)[1].split("// ==============================================================", 1)[0]
        self.assertIn("if (interboardWifiConnectPending && wifiCredentialsLoaded)", wifi_tick)
        self.assertIn("WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());", wifi_tick)

    def test_existing_uart_and_relay_pin_definitions_are_unchanged(self):
        for source in (MAIN, BACKUP):
            self.assertIn("#define INTERBOARD_UART_TX_PIN TX", source)
            self.assertIn("#define INTERBOARD_UART_RX_PIN RX", source)
            self.assertIn("#define INTERBOARD_UART_BAUD   115200", source)
            for pin in range(11, 17):
                self.assertIn(f"#define PIN_RELAY_Z{pin - 10}        {pin}", source)
        self.assertIn('InterboardUart.print("FACTORY:GET\\n");', MAIN)
        self.assertIn('InterboardUart.printf("PING:%lu\\n"', MAIN)
        self.assertIn('interboardRxLine == "FACTORY:GET"', BACKUP)
        self.assertIn('InterboardUart.printf("ACK:%lu\\n"', BACKUP)


if __name__ == "__main__":
    unittest.main()
