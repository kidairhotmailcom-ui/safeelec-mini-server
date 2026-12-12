from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino").read_text(encoding="utf-8")
BACKUP = (ROOT / "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino").read_text(encoding="utf-8")


class MasterBackupWifiTransferTests(unittest.TestCase):
    def test_master_sends_runtime_credentials_until_backup_persist_ack(self):
        start = MAIN.index("void sendHeartbeat() {")
        end = MAIN.index("void checkHeartbeat() {", start)
        sender = MAIN[start:end]
        self.assertIn('wifiDoc["ssid"] = wifiSsidRuntime;', sender)
        self.assertIn('wifiDoc["pass"] = wifiPassRuntime;', sender)
        self.assertIn('InterboardUart.print("WIFI:");', sender)
        self.assertIn('line == "WIFI:ACK"', sender)
        self.assertIn("wifiCredentialsAcked = true;", sender)
        self.assertIn("serializeJson(wifiDoc, wifiPayload, sizeof(wifiPayload))", sender)
        self.assertIn("lastWifiCredentialsLoadAttemptMs", sender)
        self.assertIn("now - lastWifiCredentialsLoadAttemptMs >= 5000UL", sender)
        self.assertIn('if (line.startsWith("WIFI:"))', sender)
        self.assertIn('Wi-Fi frame received; bytes=', sender)
        self.assertIn('payload hidden', sender)
        self.assertIn('Serial.printf("[UART RX RAW] %s\\n", line.c_str());', sender)
        self.assertIn('Serial.print("[BACKUP FACTORY RX] HEX=");', sender)
        self.assertIn('line == "WIFI:NACK"', sender)
        self.assertIn('diagnosticLength = line.length() < 32 ? line.length() : 32', sender)

    def test_backup_validates_persists_and_queues_nonblocking_connect(self):
        start = BACKUP.index("void checkHeartbeat() {")
        end = BACKUP.index("void switchToBackup() {", start)
        receiver = BACKUP[start:end]
        self.assertIn('interboardRxLine.startsWith("WIFI:")', receiver)
        self.assertIn("saveWifiCredentialsToNvs(incomingSsid, incomingPass)", receiver)
        self.assertIn("loadWifiCredentials()", receiver)
        self.assertIn("if (credentialsUnchanged && routerAlreadyConnected && cloudOnline &&", receiver)
        self.assertIn(r'InterboardUart.print("WIFI:ACK\n");', receiver)
        self.assertIn(r'InterboardUart.print("WIFI:NACK\n");', receiver)
        self.assertIn("interboardWifiCloudAckPending = true;", receiver)
        self.assertIn("cloudOnline = false;", receiver)
        self.assertIn("interboardWifiConnectPending = true;", receiver)

        start = BACKUP.index("void wifiTick() {")
        end = BACKUP.index("// ==============================================================", start)
        wifi_tick = BACKUP[start:end]
        self.assertIn("if (interboardWifiConnectPending && wifiCredentialsLoaded)", wifi_tick)
        self.assertIn("WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());", wifi_tick)
        self.assertIn("if (up && cloudOnline && interboardWifiCloudAckPending)", wifi_tick)
        self.assertIn('cloudResult(code >= 200 && code < 300, "status");', BACKUP)
        self.assertNotIn('cloudResult(code > 0 && code < 500, "status");', BACKUP)
        self.assertIn(r'InterboardUart.print("WIFI:ACK\n");', wifi_tick)

    def test_existing_uart_and_relay_pin_definitions_are_unchanged(self):
        for source in (MAIN, BACKUP):
            self.assertIn("#define INTERBOARD_UART_TX_PIN 17", source)
            self.assertIn("#define INTERBOARD_UART_RX_PIN 18", source)
            self.assertIn("(pin >= 4 && pin <= 16)", source)
            self.assertNotIn("(pin >= 4 && pin <= 18)", source)
            self.assertIn("#define INTERBOARD_UART_BAUD   115200", source)
            for pin in range(11, 17):
                self.assertIn(f"#define PIN_RELAY_Z{pin - 10}        {pin}", source)

        self.assertNotIn(r'InterboardUart.print("FACTORY:GET\n");', MAIN)
        self.assertIn(r'InterboardUart.printf("PING:%lu\n"', MAIN)
        self.assertIn('interboardRxLine == "FACTORY:GET"', BACKUP)
        self.assertIn(r'InterboardUart.printf("ACK:%lu\n"', BACKUP)

    def test_uart2_gpio17_18_is_separate_from_rom_flasher_and_paused_in_rom_mode(self):
        main = MAIN
        backup = BACKUP
        for source in (main, backup):
            self.assertIn("#define INTERBOARD_UART_TX_PIN 17", source)
            self.assertIn("#define INTERBOARD_UART_RX_PIN 18", source)
            self.assertIn("static HardwareSerial InterboardUart(2);", source)

        self.assertIn("#define BACKUP_UART_TX_PIN   TX", main)
        self.assertIn("#define BACKUP_UART_RX_PIN   RX", main)
        self.assertIn("static HardwareSerial BackupRomUart(1);", (ROOT / "firmware-source/SAFE-ELEC-MAIN/BackupRomFlasher.h").read_text(encoding="utf-8"))
        self.assertIn("Pause heartbeat while BACKUP is in ROM bootloader", main)
        self.assertIn("backupRomFlashActive = true;", main)
        self.assertIn("backupRomFlashActive = false;", main)
        self.assertIn("InterboardUart.end();", main)
        self.assertIn("InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1, INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);", main)

    def test_credentials_are_not_written_to_serial_logs(self):
        for source in (MAIN, BACKUP):
            for line in source.splitlines():
                if "Serial." in line:
                    self.assertNotIn("wifiPassRuntime", line)
                    self.assertNotIn("incomingPass", line)
                    self.assertNotIn("wifiPayload", line)


if __name__ == "__main__":
    unittest.main()
