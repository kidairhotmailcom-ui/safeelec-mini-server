import unittest
from unittest.mock import Mock, patch

import main


class FakeResponse:
    def __init__(self, payload, headers=None):
        self.payload = payload
        self.headers = headers or {}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class SafeElecProjectIsolationTests(unittest.TestCase):
    def test_jarvis_fleet_reports_native_safe_elec_project_and_reads_only_its_registry(self):
        rows = [{
            "device_id": "SAFE-A", "device_name": "Main panel",
            "installation_status": "awaiting_installation", "customer_id": "C1",
            "site_name": "SITE-A", "province": "Udon Thani", "site_type": "main",
            "is_online": False, "last_seen": None, "last_payload": {}, "created_at": "2026-12-03T00:00:00Z",
        }]
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch("main.requests.get", return_value=FakeResponse(rows, {"Content-Range": "0-0/1"})) as get:
            response = main.app.test_client().get(
                "/api/jarvis/v1/devices",
                headers={"X-Jarvis-Integration-Token": "test-integration-token"},
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["project_id"], "safe-project-42")
        self.assertEqual(body["project_key"], main.SAFE_ELEC_PROJECT_KEY)
        self.assertEqual(body["devices"][0]["device_id"], "SAFE-A")
        requested_url = get.call_args.args[0]
        self.assertIn("/safe_elec_devices", requested_url)
        self.assertNotIn("/iot_core_devices", requested_url)
        self.assertEqual(get.call_args.kwargs["params"]["limit"], "50")

    def test_retired_device_is_never_reported_online_and_can_be_filtered(self):
        rows = [{
            "device_id": "SAFE-RETIRED", "device_name": "Retired panel",
            "installation_status": "retired", "customer_id": "C1",
            "site_name": "SITE-A", "province": "Udon Thani", "site_type": "main",
            "is_online": True, "last_seen": "2026-12-03T12:00:00+07:00",
            "last_payload": {}, "created_at": "2026-12-01T00:00:00Z",
        }]
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \\
             patch.object(main, "_db_enabled", return_value=True), \\
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \\
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \\
             patch("main.requests.get", return_value=FakeResponse(rows, {"Content-Range": "0-0/1"})) as get:
            response = main.app.test_client().get(
                "/api/jarvis/v1/devices?status=retired",
                headers={"X-Jarvis-Integration-Token": "test-integration-token"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(get.call_args.kwargs["params"]["installation_status"], "eq.retired")
        device = response.get_json()["devices"][0]
        self.assertEqual(device["status"], "retired")
        self.assertEqual(device["installation_status"], "retired")

    def test_ota_authorization_requires_active_credential_and_installed_registry_row(self):
        registry = FakeResponse([{"device_id": "SAFE-DEVICE", "installation_status": "installed"}])
        with patch.object(main, "_db_enabled", return_value=True), \\
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \\
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \\
             patch("main.requests.get", return_value=registry) as get:
            self.assertTrue(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))
        self.assertEqual(get.call_args.kwargs["params"]["installation_status"], "eq.installed")

    def test_ota_authorization_fails_closed_for_retired_or_unregistered_device(self):
        with patch.object(main, "_db_enabled", return_value=True), \\
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \\
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \\
             patch("main.requests.get", return_value=FakeResponse([])):
            self.assertFalse(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))

    def test_ota_authorization_fails_closed_when_registry_read_fails(self):
        import requests
        with patch.object(main, "_db_enabled", return_value=True), \\
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \\
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \\
             patch("main.requests.get", side_effect=requests.Timeout("timeout")):
            self.assertFalse(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))

    def test_registry_read_is_scoped_to_active_safe_elec_project(self):
        rows = [{
            "device_id": "SAFE-PROJECT-DEVICE",
            "customer_id": "CUSTOMER-1",
            "site_name": "Project device",
            "province": "Udon Thani",
            "site_type": "main",
            "is_online": False,
            "last_seen": None,
            "last_payload": {},
        }]
        scoped_devices = []
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", scoped_devices), \
             patch("main.requests.get", side_effect=[
                 FakeResponse([{"device_id": "SAFE-PROJECT-DEVICE"}]),
                 FakeResponse(rows),
             ]) as get, \
             patch("main.requests.patch") as patch_request:
            main.sync_safe_elec_device_registry()

        self.assertEqual(get.call_count, 2)
        mapping_params = get.call_args_list[0].kwargs["params"]
        self.assertEqual(mapping_params["safe_elec_project_id"], "eq.safe-project-42")
        device_params = get.call_args_list[1].kwargs["params"]
        self.assertEqual(device_params["device_id"], "in.(SAFE-PROJECT-DEVICE)")
        self.assertEqual(len(scoped_devices), 1)
        self.assertEqual(scoped_devices[0]["device_id"], "SAFE-PROJECT-DEVICE")
        patch_request.assert_not_called()

    def test_registry_does_not_read_unmapped_devices_when_project_has_no_mappings(self):
        scoped_devices = []
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", scoped_devices), \
             patch("main.requests.get", return_value=FakeResponse([])) as get:
            main.sync_safe_elec_device_registry()

        self.assertEqual(get.call_count, 1)
        self.assertIn("/safe_elec_iot_core_mappings", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["params"]["safe_elec_project_id"], "eq.safe-project-42")
        self.assertEqual(scoped_devices, [])

    def test_device_credential_lookup_requires_active_safe_elec_project_and_device(self):
        response = FakeResponse([{"device_id": "SAFE-DEVICE", "token_hash": "hash", "is_active": True}])
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch("main.requests.get", return_value=response) as get:
            record = main._safe_elec_device_record("SAFE-DEVICE")

        self.assertEqual(record["device_id"], "SAFE-DEVICE")
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["device_id"], "eq.SAFE-DEVICE")
        self.assertEqual(params["is_active"], "eq.true")

    def test_telemetry_row_uses_active_project_and_device_registry_update_is_device_scoped(self):
        observed_at = main.datetime.now().astimezone()
        patch_response = Mock()
        patch_response.raise_for_status.return_value = None
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE", "token_hash": "hash"}), \
             patch("main.requests.post", return_value=FakeResponse([])) as post_request, \
             patch("main.requests.patch", return_value=patch_response) as patch_request:
            result = main.persist_safe_elec_telemetry("SAFE-DEVICE", {"temp": 25}, observed_at)

        self.assertTrue(result)
        params = patch_request.call_args.kwargs["params"]
        self.assertEqual(params["device_id"], "eq.SAFE-DEVICE")
        self.assertEqual(post_request.call_args.kwargs["json"]["project_id"], "safe-project-42")

    def test_registry_status_update_is_scoped_to_mapped_device(self):
        rows = [{
            "device_id": "SAFE-PROJECT-DEVICE",
            "customer_id": "CUSTOMER-1",
            "site_name": "Project device",
            "province": "Udon Thani",
            "site_type": "main",
            "is_online": True,
            "last_seen": "2000-01-01T00:00:00Z",
            "last_payload": {},
        }]
        patch_response = Mock()
        patch_response.raise_for_status.return_value = None
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", []), \
             patch("main.requests.get", side_effect=[
                 FakeResponse([{"device_id": "SAFE-PROJECT-DEVICE"}]),
                 FakeResponse(rows),
             ]), \
             patch("main.requests.patch", return_value=patch_response) as patch_request:
            main.sync_safe_elec_device_registry()

        self.assertEqual(patch_request.call_count, 1)
        params = patch_request.call_args.kwargs["params"]
        self.assertEqual(params["device_id"], "eq.SAFE-PROJECT-DEVICE")


if __name__ == "__main__":
    unittest.main()
