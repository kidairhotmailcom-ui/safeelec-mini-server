from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MASTER = ROOT / "firmware-source" / "SAFE-ELEC-MAIN" / "SAFE-ELEC-MAIN.ino"
MASTER_AUTH = ROOT / "firmware-source" / "SAFE-ELEC-MAIN" / "JarvisFirmwareAuth.h"
BACKUP_AUTH = ROOT / "firmware-source" / "SAFE-ELEC-BACKUP" / "JarvisFirmwareAuth.h"


class JarvisBackupRomBridgeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.master = MASTER.read_text(encoding="utf-8")
        cls.master_auth = MASTER_AUTH.read_text(encoding="utf-8")
        cls.backup_auth = BACKUP_AUTH.read_text(encoding="utf-8")

    def test_master_cloud_worker_polls_existing_jarvis_backup_bridge(self):
        self.assertIn("jarvisBackupRomOtaTick();", self.master)
        self.assertIn("/api/jarvis/v1/firmware/backup/pending?device_id=SAFE-001", self.master)
        self.assertIn("/api/jarvis/v1/firmware/backup/claim", self.master)
        self.assertIn("/api/jarvis/v1/firmware/backup/status", self.master)
        self.assertIn("/api/jarvis/v1/firmware/backup/download/", self.master)

    def test_backup_manifest_is_verified_for_backup_identity_not_master_identity(self):
        self.assertIn('jarvisVerifyFirmwareManifestForDevice(manifest, "SAFE-001-BAK"', self.master)
        self.assertIn('deviceId != expectedDeviceId', self.master_auth)

    def test_only_application_partition_is_written_after_sha256_verification(self):
        self.assertIn("actualSha256 != expectedSha256", self.master)
        self.assertIn("backupRomFlashBegin(0x10000UL, expectedSize)", self.master)
        self.assertIn("backupRomVerifyMd5(0x10000UL, expectedSize, expectedMd5)", self.master)
        self.assertIn("backupRomLastStage = \"JARVIS_FLASH_BEGIN_APPLICATION\"", self.master)

    def test_backup_completion_requires_fresh_post_reboot_version_and_uart_ack(self):
        self.assertIn("backupDiscoveredVersion == targetVersion", self.master)
        self.assertIn("interboardLastAckMs >= rebootStartedAt", self.master)
        self.assertIn('jarvisBackupBridgeReport(updateId, "completed"', self.master)

    def test_backup_board_cannot_bypass_master_with_direct_cloud_ota(self):
        self.assertIn("if (!IS_MAIN_DEVICE) return;", self.backup_auth)
        self.assertIn("if (!IS_MAIN_DEVICE) return;", self.master_auth)

    def test_rom_flash_is_not_started_until_backup_is_discovered_and_uart_acknowledged(self):
        self.assertIn("backupDiscoveredLastSeen == 0", self.master)
        self.assertIn("interboardLastAckMs == 0", self.master)
        self.assertIn("backupEnterRomBootloader()", self.master)


if __name__ == "__main__":
    unittest.main()
