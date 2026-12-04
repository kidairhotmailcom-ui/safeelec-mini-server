import unittest
from unittest.mock import patch

import main


class DeviceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        self.original_before_request = {
            key: list(callbacks)
            for key, callbacks in main.app.before_request_funcs.items()
        }
        main.app.before_request_funcs[None] = []

    def tearDown(self):
        main.app.before_request_funcs.clear()
        main.app.before_request_funcs.update(self.original_before_request)

    def login(self, username, customer_id):
        with self.client.session_transaction() as session:
            session["username"] = username
            session["cust_id"] = customer_id

    def test_device_discovery_requires_login_instead_of_returning_empty_list(self):
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "AUTH_REQUIRED")

    @patch.object(main, "_db_enabled", return_value=False)
    @patch.object(main, "sync_safe_elec_device_registry")
    def test_owner_can_discover_master_and_backup(self, sync_registry, _db_enabled):
        self.login("admin", "ALL")
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        ids = {device["device_id"] for device in response.get_json()}
        self.assertTrue({"SAFE-001", "SAFE-001-BAK"}.issubset(ids))
        sync_registry.assert_called_once_with(timeout=2)

    @patch.object(main, "_latest_safe_elec_telemetry")
    @patch.object(main, "_db_enabled", return_value=True)
    @patch.object(main, "sync_safe_elec_device_registry")
    def test_owner_registry_response_does_not_depend_on_per_device_telemetry_reads(
        self, _sync_registry, _db_enabled, latest_telemetry
    ):
        self.login("admin", "ALL")
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        ids = {device["device_id"] for device in response.get_json()}
        self.assertTrue({"SAFE-001", "SAFE-001-BAK"}.issubset(ids))
        latest_telemetry.assert_not_called()

    @patch.object(main, "_db_enabled", return_value=False)
    @patch.object(main, "sync_safe_elec_device_registry")
    def test_customer_scope_keeps_both_assigned_pair_devices_visible(self, _sync_registry, _db_enabled):
        self.login("cust0891", "CUST-0891")
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        ids = {device["device_id"] for device in response.get_json()}
        self.assertTrue({"SAFE-001", "SAFE-001-BAK"}.issubset(ids))

    @patch.object(main, "_db_enabled", return_value=False)
    @patch.object(main, "sync_safe_elec_device_registry")
    def test_customer_scope_does_not_expose_other_customers_devices(self, _sync_registry, _db_enabled):
        self.login("cust0002", "CUST-0002")
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), [])

    @patch.object(main, "_db_enabled", return_value=False)
    @patch.object(main, "sync_safe_elec_device_registry")
    def test_legacy_session_recovers_customer_scope_and_discovers_pair(self, _sync_registry, _db_enabled):
        with self.client.session_transaction() as session:
            session["username"] = "cust0891"
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get("/api/devices").status_code, 200)
        with self.client.session_transaction() as session:
            self.assertEqual(session.get("cust_id"), "CUST-0891")
        ids = {device["device_id"] for device in response.get_json()}
        self.assertTrue({"SAFE-001", "SAFE-001-BAK"}.issubset(ids))

    def test_unknown_legacy_user_without_customer_scope_is_explicit_error(self):
        with self.client.session_transaction() as session:
            session["username"] = "unknown-user"
        response = self.client.get("/api/devices")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "CUSTOMER_SCOPE_MISSING")


if __name__ == "__main__":
    unittest.main()
