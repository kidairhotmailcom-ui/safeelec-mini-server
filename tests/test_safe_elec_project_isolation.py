import unittest
from unittest.mock import Mock, patch

import main


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class SafeElecProjectIsolationTests(unittest.TestCase):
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
        mapping = FakeResponse([{"device_id": "SAFE-DEVICE"}])
        credential = FakeResponse([{"device_id": "SAFE-DEVICE", "token_hash": "hash", "is_active": True}])
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch("main.requests.get", side_effect=[mapping, credential]) as get:
            record = main._safe_elec_device_record("SAFE-DEVICE")

        self.assertEqual(record["device_id"], "SAFE-DEVICE")
        self.assertEqual(get.call_count, 2)
        mapping_params = get.call_args_list[0].kwargs["params"]
        self.assertEqual(mapping_params["safe_elec_project_id"], "eq.safe-project-42")
        self.assertEqual(mapping_params["mapping_status"], "eq.active")
        params = get.call_args_list[1].kwargs["params"]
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
