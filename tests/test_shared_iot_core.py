import os
import unittest
from datetime import datetime
from unittest.mock import patch

import main


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class SharedIotCoreTests(unittest.TestCase):
    def test_snapshot_reads_shared_registry_and_checks_master_backup_pair(self):
        project = [{"id": "project-1", "project_key": "shared-project", "status": "active"}]
        devices = [
            {
                "id": "device-master-uuid", "device_key": "ESP-MASTER",
                "display_name": "ESP MASTER", "device_type": "esp32",
                "hardware_model": "ESP32", "role": "master", "status": "online",
                "capabilities": {"heartbeat": True}, "metadata": {},
                "last_seen_at": "2026-12-02T00:00:00Z", "firmware_version": "1.0"
            },
            {
                "id": "device-backup-uuid", "device_key": "ESP-BACKUP",
                "display_name": "ESP BACKUP", "device_type": "esp32",
                "hardware_model": "ESP32", "role": "backup", "status": "pending",
                "capabilities": {"heartbeat": True, "failover_peer": "ESP-MASTER"},
                "metadata": {"partner_device_key": "ESP-MASTER"},
                "last_seen_at": None, "firmware_version": "1.0"
            },
        ]
        telemetry = [{"device_id": "device-master-uuid", "received_at": "2026-12-02T00:00:00Z"}]
        with patch.dict(os.environ, {"AUTO_IOT_PROJECT_KEY": "auto-iot-project"}), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch.object(main, "SUPABASE_SERVICE_ROLE_KEY", "test-only"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get", side_effect=[
                 FakeResponse(project), FakeResponse(devices), FakeResponse(telemetry)
             ]) as get:
            snapshot = main.load_auto_iot_core_snapshot()

        self.assertTrue(snapshot["connected"])
        self.assertEqual(snapshot["device_pair"]["status"], "valid")
        self.assertEqual(snapshot["device_pair"]["master_device_key"], "ESP-MASTER")
        self.assertEqual(snapshot["device_pair"]["backup_device_key"], "ESP-BACKUP")
        self.assertEqual(len(snapshot["devices"]), 2)
        self.assertEqual(snapshot["product_bindings"]["status"], "missing_or_unverified")
        self.assertFalse(snapshot["devices"][0]["sensor_profile_reference_present"])
        requested_urls = [call.args[0] for call in get.call_args_list]
        self.assertTrue(any("/iot_core_devices" in url for url in requested_urls))
        self.assertTrue(any("/iot_core_telemetry" in url for url in requested_urls))
        self.assertFalse(any("safe_elec_iot_core_mappings" in url for url in requested_urls))
        self.assertFalse(any("safe_elec_devices" in url for url in requested_urls))
        self.assertNotIn("payload", snapshot["devices"][0])


    def test_auto_iot_water_profile_requires_explicit_id_type_unit_and_calibration(self):
        missing = main._summarize_auto_iot_water_profile({})
        self.assertEqual(missing["status"], "missing_or_unverified")
        self.assertFalse(missing["calibration_configured"])
        valid = main._summarize_auto_iot_water_profile({
            "sensor_profile_ids": {"auto_iot_pro": "water-main-v1"},
            "sensor_profiles": {"auto_iot_pro": {
                "profile_id": "water-main-v1", "sensor_type": "water_meter",
                "unit": "L", "liters_per_pulse": 1.0,
            }},
        })
        self.assertEqual(valid["status"], "ready")
        self.assertTrue(valid["calibration_configured"])

    def test_auto_iot_water_profile_rejects_wrong_type_identity_or_calibration(self):
        invalid_profiles = [
            {"profile_id": "wrong-id", "sensor_type": "water_meter", "unit": "L", "liters_per_pulse": 1},
            {"profile_id": "water-v1", "sensor_type": "electric_meter", "unit": "L", "liters_per_pulse": 1},
            {"profile_id": "water-v1", "sensor_type": "water_meter", "unit": "L", "liters_per_pulse": 0},
            {"profile_id": "water-v1", "sensor_type": "water_meter", "unit": "kWh", "liters_per_pulse": 1},
        ]
        for profile in invalid_profiles:
            with self.subTest(profile=profile):
                result = main._summarize_auto_iot_water_profile({
                    "sensor_profile_ids": {"auto_iot_pro": "water-v1"},
                    "sensor_profiles": {"auto_iot_pro": profile},
                })
                self.assertEqual(result["status"], "needs_configuration")

    def test_auto_iot_refuses_to_read_the_safe_elec_project(self):
        with patch.dict(os.environ, {"AUTO_IOT_PROJECT_KEY": "safe-elec-v4-2"}), \
             patch.object(main, "SAFE_ELEC_PROJECT_KEY", "safe-elec-v4-2"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get") as get:
            snapshot = main.load_auto_iot_core_snapshot()

        self.assertFalse(snapshot["connected"])
        self.assertEqual(snapshot["reason"], "AUTO_IOT_PROJECT_SCOPE_CONFLICT")
        self.assertEqual(snapshot["devices"], [])
        get.assert_not_called()

    def test_auto_iot_endpoint_does_not_expose_safe_elec_sensor_or_relay_fields(self):
        snapshot = {
            "configured": True, "connected": True,
            "project_key": "shared-project", "project_status": "active",
            "device_pair": {"status": "valid"},
            "devices": [{
                "device_key": "ESP-MASTER", "role": "MASTER",
                "registry_status": "online", "sensor_profile_id": None,
                "sensor_profile_reference_present": False,
            }]
        }
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch("main.load_auto_iot_core_snapshot", return_value=snapshot):
            client = main.app.test_client()
            response = client.get(
                "/api/jarvis/v1/auto-iot/health",
                headers={"X-Jarvis-Integration-Token": "test-integration-token"}
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["service"], "AUTO IoT PRO")
        self.assertEqual(body["device_pair"]["status"], "valid")
        device = body["devices"][0]
        for forbidden in ("current_temp", "humidity", "relay_state", "safety_lock", "fault_list", "iot_core_payload"):
            self.assertNotIn(forbidden, device)

    def test_master_only_is_a_supported_pre_hardware_state(self):
        summary = main._summarize_iot_core_device_pair([
            {
                "device_key": "SAFE-001", "role": "MASTER",
                "hardware_connection_status": "awaiting_hardware",
            }
        ])
        self.assertEqual(summary["status"], "master_only")
        self.assertEqual(summary["master_device_key"], "SAFE-001")
        self.assertEqual(summary["backup_connection_status"], "not_registered")

    def test_registered_backup_is_not_reported_as_connected_without_fresh_telemetry(self):
        summary = main._summarize_iot_core_device_pair([
            {
                "device_key": "SAFE-001", "role": "MASTER",
                "hardware_connection_status": "awaiting_hardware",
            },
            {
                "device_key": "SAFE-001-BAK", "role": "BACKUP",
                "partner_device_key": "SAFE-001", "registry_status": "pending",
                "hardware_connection_status": "awaiting_hardware",
            },
        ])
        self.assertEqual(summary["status"], "valid")
        self.assertEqual(summary["backup_registry_status"], "pending")
        self.assertEqual(summary["backup_connection_status"], "awaiting_hardware")
        self.assertEqual(summary["master_connection_status"], "awaiting_hardware")

    def test_live_state_requires_recent_telemetry_not_registry_status(self):
        now = datetime.fromisoformat("2026-12-02T00:01:00+00:00")
        self.assertTrue(main._iot_activity_is_live("2026-12-02T00:00:30Z", now=now))
        self.assertFalse(main._iot_activity_is_live("2026-12-02T00:00:00Z", now=now))
        self.assertFalse(main._iot_activity_is_live(None, now=now))

    def test_product_binding_requires_only_the_current_project_product(self):
        rows = [
            {"device_key": "SAFE-001", "product_systems": ["auto_iot_pro"]},
            {"device_key": "SAFE-001-BAK", "product_systems": ["auto_iot_pro"]},
        ]
        summary = main._summarize_product_bindings(rows)
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["required_products"], ["auto_iot_pro"])
        self.assertTrue(summary["devices"]["SAFE-001"]["auto_iot_pro"])
        self.assertTrue(summary["devices"]["SAFE-001-BAK"]["auto_iot_pro"])

    def test_product_binding_does_not_assume_auto_iot_when_only_safe_elec_is_declared(self):
        rows = [
            {"device_key": "SAFE-001", "product_systems": []},
            {"device_key": "SAFE-001-BAK", "product_systems": ["safe_elec"]},
        ]
        summary = main._summarize_product_bindings(rows)
        self.assertEqual(summary["status"], "missing_or_unverified")
        self.assertFalse(summary["devices"]["SAFE-001"]["auto_iot_pro"])
        self.assertFalse(summary["devices"]["SAFE-001-BAK"]["auto_iot_pro"])

    def test_pair_validation_fails_closed_when_backup_points_to_wrong_master(self):
        rows = [
            {"device_key": "ESP-MASTER", "role": "MASTER"},
            {"device_key": "ESP-BACKUP", "role": "BACKUP", "partner_device_key": "OTHER-MASTER"},
        ]
        summary = main._summarize_iot_core_device_pair(rows)
        self.assertEqual(summary["status"], "incomplete_or_mismatched")

    def test_pair_validation_rejects_same_device_as_master_and_backup(self):
        rows = [
            {"device_key": "ESP-ONE", "role": "MASTER"},
            {"device_key": "ESP-ONE", "role": "BACKUP", "partner_device_key": "ESP-ONE"},
        ]
        summary = main._summarize_iot_core_device_pair(rows)
        self.assertEqual(summary["status"], "incomplete_or_mismatched")

    def test_duplicate_product_binding_rows_fail_closed_if_any_row_is_incomplete(self):
        rows = [
            {"device_key": "ESP-ONE", "product_systems": ["safe_elec", "auto_iot_pro"]},
            {"device_key": "ESP-ONE", "product_systems": ["safe_elec"]},
        ]
        summary = main._summarize_product_bindings(rows)
        self.assertEqual(summary["status"], "missing_or_unverified")
        self.assertFalse(summary["devices"]["ESP-ONE"]["auto_iot_pro"])


if __name__ == "__main__":
    unittest.main()
