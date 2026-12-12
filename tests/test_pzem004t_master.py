from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino").read_text(encoding="utf-8")
BACKUP_ROM = (ROOT / "firmware-source/SAFE-ELEC-MAIN/BackupRomFlasher.h").read_text(encoding="utf-8")


class Pzem004tMasterTests(unittest.TestCase):
    def test_pzem_uses_separate_uart_and_unused_gpio(self):
        self.assertIn("#define PZEM_RX_PIN 5", MAIN)
        self.assertIn("#define PZEM_TX_PIN 21", MAIN)
        self.assertIn("static HardwareSerial PzemUart(0);", MAIN)
        self.assertIn("static HardwareSerial InterboardUart(2);", MAIN)
        self.assertIn("BackupRomUart(1)", BACKUP_ROM)

    def test_pzem_supports_single_and_three_phase_modes(self):
        self.assertIn("#define PZEM_PHASE_MODE 3", MAIN)
        self.assertIn("#define PZEM_ADDR_L1 0x01", MAIN)
        self.assertIn("#define PZEM_ADDR_L2 0x02", MAIN)
        self.assertIn("#define PZEM_ADDR_L3 0x03", MAIN)
        self.assertIn("PZEM_PHASE_MODE == 1", MAIN)

    def test_pzem_reads_all_required_measurements(self):
        for field in ("voltage", "current", "powerW", "energyWh", "frequency", "pf"):
            self.assertIn("out." + field, MAIN)
        self.assertIn("pzemCrc16", MAIN)
        self.assertIn("PZEM_SET_L1", MAIN)
        self.assertIn("PZEM_SET_L2", MAIN)
        self.assertIn("PZEM_SET_L3", MAIN)
        self.assertIn("PZEM_READ", MAIN)

    def test_original_relay_and_interboard_pins_remain_unchanged(self):
        for gpio in range(11, 17):
            self.assertIn(f"#define PIN_RELAY_Z{gpio - 10}        {gpio}", MAIN)
        self.assertIn("#define INTERBOARD_UART_BAUD   115200", MAIN)
        self.assertIn("InterboardUart(2)", MAIN)


if __name__ == "__main__":
    unittest.main()
