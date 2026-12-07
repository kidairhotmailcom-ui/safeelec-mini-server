import hashlib
import unittest
from unittest.mock import patch

import main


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


if __name__ == "__main__":
    unittest.main()
