import hashlib
import unittest
from unittest.mock import patch

import main


class SecurityControlTests(unittest.TestCase):
    def _client(self):
        sync_patch = patch.object(main, "sync_safe_elec_device_registry")
        sync_patch.start()
        self.addCleanup(sync_patch.stop)
        devices_patch = patch.object(main, "devices", [])
        devices_patch.start()
        self.addCleanup(devices_patch.stop)
        return main.app.test_client()

    def _login_session(self, client, username="admin", role="admin", csrf="test-csrf"):
        with client.session_transaction() as sess:
            sess["username"] = username
            sess["role"] = role
            sess["cust_id"] = "ALL" if role == "admin" else "CUST-0891"
            sess["csrf_token"] = csrf

    def test_anonymous_user_cannot_change_relay_state(self):
        client = self._client()
        with patch.dict(main.relay_state, {"SAFE-001": {"z1": True}}, clear=True):
            response = client.post("/api/command/set", json={
                "device_id": "SAFE-001", "zone": "z1", "state": False
            })
            self.assertIn(response.status_code, (302, 401))
            self.assertTrue(main.relay_state["SAFE-001"]["z1"])

    def test_customer_cannot_change_relay_even_with_valid_csrf(self):
        client = self._client()
        self._login_session(client, username="cust0891", role="customer")
        with patch.dict(main.relay_state, {"SAFE-001": {"z1": True}}, clear=True):
            response = client.post("/api/command/set",
                headers={"X-CSRF-Token": "test-csrf"},
                json={"device_id": "SAFE-001", "zone": "z1", "state": False})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json()["error"], "ADMIN_REQUIRED")
            self.assertTrue(main.relay_state["SAFE-001"]["z1"])

    def test_admin_requires_csrf_token(self):
        client = self._client()
        self._login_session(client)
        with patch.dict(main.relay_state, {"SAFE-001": {"z1": True}}, clear=True):
            response = client.post("/api/command/set",
                json={"device_id": "SAFE-001", "zone": "z1", "state": False})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.get_json()["error"], "CSRF_VALIDATION_FAILED")
            self.assertTrue(main.relay_state["SAFE-001"]["z1"])

    def test_admin_with_csrf_can_update_only_requested_software_state(self):
        client = self._client()
        self._login_session(client)
        with patch.dict(main.relay_state, {"SAFE-001": {"z1": True}}, clear=True):
            response = client.post("/api/command/set",
                headers={"X-CSRF-Token": "test-csrf"},
                json={"device_id": "SAFE-001", "zone": "z1", "state": False})
            self.assertEqual(response.status_code, 200)
            self.assertFalse(main.relay_state["SAFE-001"]["z1"])

    def test_relay_state_must_be_boolean(self):
        client = self._client()
        self._login_session(client)
        response = client.post("/api/command/set",
            headers={"X-CSRF-Token": "test-csrf"},
            json={"device_id": "SAFE-001", "zone": "z1", "state": "false"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "INVALID_STATE")

    def test_unknown_device_or_zone_is_rejected(self):
        client = self._client()
        self._login_session(client)
        response = client.post("/api/command/set",
            headers={"X-CSRF-Token": "test-csrf"},
            json={"device_id": "UNKNOWN", "zone": "z1", "state": False})
        self.assertEqual(response.status_code, 404)

    def test_login_form_issues_csrf_token_and_rejects_missing_token(self):
        client = self._client()
        response = client.get("/login")
        self.assertEqual(response.status_code, 200)
        with client.session_transaction() as sess:
            self.assertTrue(sess.get("login_csrf_token"))
        response = client.post("/do_login", data={"username": "admin", "password": "anything"})
        self.assertEqual(response.status_code, 302)
        with client.session_transaction() as sess:
            self.assertNotIn("username", sess)

    def test_customer_cannot_trigger_admin_email_test(self):
        client = self._client()
        self._login_session(client, username="cust0891", role="customer")
        response = client.get("/admin/test-email")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "ADMIN_REQUIRED")
    def test_pbkdf2_password_hash_verification(self):
        salt = "security-test-salt"
        iterations = 100000
        digest = hashlib.pbkdf2_hmac("sha256", b"correct horse", salt.encode(), iterations).hex()
        encoded = "pbkdf2_sha256$" + str(iterations) + "$" + salt + "$" + digest
        with patch.dict(main._USER_PASSWORD_HASHES, {"admin": encoded}, clear=True):
            self.assertTrue(main.verify_user_password("admin", "correct horse"))
            self.assertFalse(main.verify_user_password("admin", "wrong password"))


if __name__ == "__main__":
    unittest.main()
