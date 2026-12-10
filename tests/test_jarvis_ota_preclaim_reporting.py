from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MASTER_AUTH = ROOT / "firmware-source" / "SAFE-ELEC-MAIN" / "JarvisFirmwareAuth.h"


class JarvisOtaPreclaimReportingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MASTER_AUTH.read_text(encoding="utf-8")

    def test_manifest_and_url_rejection_are_reported_to_jarvis(self):
        self.assertIn('jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_MANIFEST_OR_URL_REJECTED")', self.source)

    def test_preferences_and_replay_rejections_are_reported_to_jarvis(self):
        self.assertIn('jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_OTA_PREFERENCES_OPEN_FAILED")', self.source)
        self.assertIn('jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_NONCE_REPLAY")', self.source)

    def test_claim_failure_is_reported_with_http_code(self):
        self.assertIn('jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_CLAIM_FAILED_HTTP_" + String(claimHttpCode))', self.source)

    def test_preclaim_report_requires_a_server_issued_update_id(self):
        helper_start = self.source.index("static void jarvisFirmwareReportPreclaimFailure")
        helper_end = self.source.index("static bool jarvisFirmwareClaim", helper_start)
        helper = self.source[helper_start:helper_end]
        self.assertIn("if (updateId.length() != 36) return;", helper)
        self.assertIn('jarvisFirmwareReport(updateId, "failed", reason)', helper)


if __name__ == "__main__":
    unittest.main()
