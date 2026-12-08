import hashlib
import pathlib
import unittest
from unittest.mock import patch

import main


ROOT = pathlib.Path(__file__).resolve().parents[1]
MAIN_SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")


class DualDeviceCredentialTests(unittest.TestCase):
    def test_current_and_previous_device_tokens_are_both_accepted(self):
        old_token = "legacy-device-token".ljust(48, "x")
        new_token = "jarvis-vault-device-token".ljust(48, "y")
        record = {
            "is_active": True,
            "token_hash": hashlib.sha256(new_token.encode("utf-8")).hexdigest(),
            "previous_token_hash": hashlib.sha256(old_token.encode("utf-8")).hexdigest(),
        }
        with patch.object(main, "_safe_elec_device_record", return_value=record):
            self.assertTrue(main._safe_elec_token_valid("SAFE-001", new_token))
            self.assertTrue(main._safe_elec_token_valid("SAFE-001", old_token))

    def test_invalid_or_inactive_device_tokens_are_rejected(self):
        token = "jarvis-vault-device-token".ljust(48, "y")
        record = {
            "is_active": False,
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "previous_token_hash": None,
        }
        with patch.object(main, "_safe_elec_device_record", return_value=record):
            self.assertFalse(main._safe_elec_token_valid("SAFE-001", token))
        with patch.object(main, "_safe_elec_device_record", return_value=None):
            self.assertFalse(main._safe_elec_token_valid("SAFE-001", token))

    def test_only_jarvis_hash_sync_payloads_for_the_two_registered_devices_are_accepted(self):
        digest = "a" * 64
        payload, error = main.validate_jarvis_credential_sync_payload({
            "device_id": "SAFE-001",
            "token_hash": digest,
            "previous_token_hash": "b" * 64,
            "is_active": True,
        })
        self.assertIsNone(error)
        self.assertEqual(payload["device_id"], "SAFE-001")
        self.assertEqual(payload["token_hash"], digest)

    def test_jarvis_hash_sync_rejects_unknown_devices_malformed_hashes_and_non_boolean_status(self):
        base = {"device_id": "SAFE-001", "token_hash": "a" * 64, "is_active": True}
        for change, expected in [
            ({"device_id": "SAFE-999"}, "INVALID_SAFE_ELEC_DEVICE"),
            ({"token_hash": "not-a-hash"}, "INVALID_DEVICE_TOKEN_HASH"),
            ({"previous_token_hash": "bad"}, "INVALID_PREVIOUS_DEVICE_TOKEN_HASH"),
            ({"is_active": "true"}, "INVALID_DEVICE_CREDENTIAL_STATUS"),
        ]:
            payload, error = main.validate_jarvis_credential_sync_payload({**base, **change})
            self.assertIsNone(payload)
            self.assertEqual(error, expected)

    def test_safe_elec_does_not_accept_a_separate_environment_token_registry(self):
        self.assertNotIn("DEVICE_TOKENS_JSON", MAIN_SOURCE)
        self.assertNotIn("DEVICE_TOKENS.get(", MAIN_SOURCE)
        self.assertIn("/api/jarvis/v1/device-credentials/sync", MAIN_SOURCE)


if __name__ == "__main__":
    unittest.main()
