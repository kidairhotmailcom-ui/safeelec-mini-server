import copy
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import main


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class MissingTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.original_devices = copy.deepcopy(main.devices)

    def tearDown(self):
        main.devices[:] = self.original_devices

    def test_template_does_not_claim_nominal_sensor_values_before_telemetry(self):
        device = copy.deepcopy(main.TEMPLATE)
        self.assertIsNone(device["v_l1_l2"])
        self.assertIsNone(device["v_l2_l3"])
        self.assertIsNone(device["v_l3_l1"])
        self.assertIsNone(device["a_l1"])
        self.assertIsNone(device["z1_v"])
        self.assertIsNone(device["gnd_resistance_ohm"])
        self.assertIsNone(device["gnd_system_ok"])
        self.assertIsNone(device["balance_3ph_ok"])

    def test_check_all_keeps_missing_measurements_unknown_without_crashing(self):
        device = copy.deepcopy(main.TEMPLATE)
        device["device_id"] = "SAFE-001"
        device["is_online"] = False
        with patch.object(main, "trigger_alert"):
            main.check_all(device)
        self.assertIsNone(device["balance_3ph_ok"])
        self.assertIsNone(device["z_balance_ok"])
        self.assertIsNone(device["gnd_system_ok"])
        self.assertEqual(device["sensors"]["v_l1_l2"]["value"], "รอข้อมูล")
        self.assertIsNone(device["sensors"]["v_l1_l2"]["ok"])
        self.assertEqual(device["sensors"]["gnd_resist"]["value"], "รอข้อมูล")
        self.assertIsNone(device["sensors"]["gnd_resist"]["ok"])

    def test_partial_snapshot_clears_fields_not_reported_in_that_snapshot(self):
        device = copy.deepcopy(main.TEMPLATE)
        device.update({
            "v_l1_l2": 380.0, "v_l2_l3": 380.0, "v_l3_l1": 380.0,
            "a_l1": 1.0, "z1_v": 220.0, "gnd_resistance_ohm": 5.0,
        })
        device["sensors"]["sens_current"]["value"] = "old reading"
        main._apply_dashboard_telemetry(device, {
            "payload": {
                "sens_current": "L1 1.0 A | L2 1.1 A | L3 1.2 A",
                "sens_volt": "12.0 V (ค่าที่คำนวณจาก L-N)",
            },
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        self.assertTrue(device["is_online"])
        self.assertIsNone(device["v_l1_l2"])
        self.assertIsNone(device["a_l1"])
        self.assertIsNone(device["z1_v"])
        self.assertIsNone(device["gnd_resistance_ohm"])
        self.assertEqual(device["sensors"]["sens_current"]["value"], "L1 1.0 A | L2 1.1 A | L3 1.2 A")
        self.assertEqual(device["sensors"]["sens_volt"]["value"], "12.0 V (ค่าที่คำนวณจาก L-N)")
        self.assertIsNone(device["sensors"]["sens_volt"]["ok"])

    def test_stale_snapshot_clears_all_numeric_measurements_and_relay_readback(self):
        device = copy.deepcopy(main.TEMPLATE)
        old_time = (
            datetime.now(timezone.utc)
            - timedelta(seconds=main.CONFIG["STANDARD"]["OFFLINE_SEC"] + 10)
        ).isoformat()
        main._apply_dashboard_telemetry(device, {
            "payload": {
                "current_temp": 28.5, "v_l1_l2": 380.0, "a_l1": 2.0,
                "gnd_resistance_ohm": 5.0, "z_state_1": True, "z_gpio_level_1": "HIGH",
            },
            "received_at": old_time,
        })
        self.assertFalse(device["is_online"])
        self.assertEqual(device["telemetry_status"], "stale")
        self.assertIsNone(device["current_temp"])
        self.assertIsNone(device["v_l1_l2"])
        self.assertIsNone(device["a_l1"])
        self.assertIsNone(device["gnd_resistance_ohm"])
        self.assertIsNone(device["relay_state"]["z1"])
        self.assertIsNone(device["relay_gpio_levels"]["z1"])

    def test_dashboard_snapshot_retains_raw_telemetry_for_search_and_detail_view(self):
        device = copy.deepcopy(main.TEMPLATE)
        payload = {
            "device_id": "SAFE-001",
            "ip_address": "192.168.1.53",
            "firmware_version": "V4.2-R1-MAIN",
            "z_name_1": "ไฟหน้าร้านใต้กันสาด",
            "sens_current": "L1 1.6 A | L2 1.2 A | L3 1.5 A",
        }
        main._apply_dashboard_telemetry(device, {
            "payload": payload,
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
        self.assertEqual(device["telemetry_payload"], payload)
        self.assertEqual(device["ip_address"], "192.168.1.53")
        self.assertEqual(device["firmware_version"], "V4.2-R1-MAIN")

    def test_unknown_backup_link_is_not_reported_as_online_or_failed(self):
        device = copy.deepcopy(main.TEMPLATE)
        device["role"] = "MASTER"
        device["partner_online"] = None
        faults = main.check_dual_backup(device)
        self.assertEqual(faults, [])
        self.assertEqual(device["sensors"]["dualmode"]["value"], "รอข้อมูลสถานะตัวสำรอง")
        self.assertIsNone(device["sensors"]["dualmode"]["ok"])

    def test_balance_requires_three_real_numeric_readings(self):
        self.assertIsNone(main.check_balance(1.0, None, 1.0))
        self.assertIsNone(main.check_balance(1.0, float("nan"), 1.0))
        self.assertTrue(main.check_balance(1.0, 1.0, 1.0))

    def test_registry_sync_rehydrates_sensor_values_from_last_persisted_payload(self):
        now = datetime.now(timezone.utc).isoformat()
        mappings = [{"device_id": "SAFE-001"}]
        registry = [{
            "device_id": "SAFE-001", "customer_id": "CUST-0891",
            "site_name": "แผงหลัก+ย่อย อาคารหลัก", "province": "ขอนแก่น",
            "site_type": "main", "is_online": True, "last_seen": now,
            "last_payload": {
                "device_role": "MASTER",
                "sens_current": "L1 1.0 A | L2 1.1 A | L3 1.2 A",
                "sens_temp": "28.5 °C",
                "sens_volt": "12.0 V (ค่าที่คำนวณจาก L-N)",
                "sens_ground": "11.0 (สเกลยังไม่ยืนยัน)",
                "current_temp": 28.5,
                "z_state_1": False, "z_gpio_level_1": "LOW",
            },
        }]
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="project-1"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch("main.requests.get", side_effect=[FakeResponse(mappings), FakeResponse(registry)]):
            main.sync_safe_elec_device_registry()
        device = next(row for row in main.devices if row["device_id"] == "SAFE-001")
        self.assertTrue(device["is_online"])
        self.assertEqual(device["role"], "MASTER")
        self.assertEqual(device["sensors"]["sens_current"]["value"], "L1 1.0 A | L2 1.1 A | L3 1.2 A")
        self.assertEqual(device["sensors"]["sens_temp"]["value"], "28.5 °C")
        self.assertEqual(device["sensors"]["sens_volt"]["value"], "12.0 V (ค่าที่คำนวณจาก L-N)")
        self.assertIsNone(device["v_l1_l2"])
        self.assertIsNone(device["gnd_resistance_ohm"])

    def test_dashboard_first_paint_includes_controls_and_sensor_data(self):
        device = copy.deepcopy(main.TEMPLATE)
        device.update({
            "device_id": "SAFE-001",
            "customer_id": "CUST-0891",
            "site_name": "แผงหลัก อาคารหลัก",
            "province": "ขอนแก่น",
            "role": "MASTER",
            "is_online": True,
            "firmware_version": "V4.2-R1-MAIN",
            "last_updated": "10:35:46",
            "telemetry_payload": {
                "z_name_1": "ไฟหน้าร้านใต้กันสาด",
                "sens_current": "L1 2.7 A | L2 2.1 A | L3 2.2 A",
                "sens_temp": "30.6 °C",
            },
            "relay_state": {f"z{i}": False for i in range(1, 7)},
            "relay_gpio_levels": {f"z{i}": "LOW" for i in range(1, 7)},
        })
        main.devices.append(device)
        try:
            with patch.object(main, "sync_safe_elec_device_registry"):
                client = main.app.test_client()
                with client.session_transaction() as session:
                    session["username"] = "admin"
                    session["cust_id"] = "ALL"
                    session["name"] = "ผู้ดูแลระบบ"
                response = client.get("/dashboard")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Z1".encode("utf-8"), response.data)
            self.assertIn("zone-label-input".encode("utf-8"), response.data)
            self.assertNotIn("ไฟหน้าร้านใต้กันสาด".encode("utf-8"), response.data)
            self.assertIn("L1 2.7 A".encode("utf-8"), response.data)
            self.assertNotIn("GPIO11".encode("utf-8"), response.data)
            self.assertNotIn("ตัวหลักเสีย สำรองทำงานแทนทันที".encode("utf-8"), response.data)
        finally:
            main.devices[:] = self.original_devices

    def test_dashboard_server_renders_only_devices_in_the_logged_in_customer_scope(self):
        visible = copy.deepcopy(main.TEMPLATE)
        visible.update({
            "device_id": "SAFE-001",
            "customer_id": "CUST-0891",
            "site_name": "แผงหลัก อาคารหลัก",
            "province": "ขอนแก่น",
            "is_online": True,
            "firmware_version": "V4.2-R1-MAIN",
            "last_updated": "2026-12-05 10:00:00",
        })
        hidden = copy.deepcopy(main.TEMPLATE)
        hidden.update({
            "device_id": "OTHER-CUSTOMER-DEVICE",
            "customer_id": "CUST-0002",
            "site_name": "อุปกรณ์อีกลูกค้า",
        })
        main.devices.extend([visible, hidden])
        try:
            with patch.object(main, "sync_safe_elec_device_registry"):
                client = main.app.test_client()
                with client.session_transaction() as session:
                    session["username"] = "cust0891"
                    session["cust_id"] = "CUST-0891"
                response = client.get("/dashboard")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"SAFE-001", response.data)
            self.assertIn("แผงหลัก อาคารหลัก".encode("utf-8"), response.data)
            self.assertNotIn(b"CUST-0891", response.data)
            self.assertNotIn(b"OTHER-CUSTOMER-DEVICE", response.data)
        finally:
            main.devices[:] = [
                device for device in main.devices
                if device.get("device_id") not in {"SAFE-001", "OTHER-CUSTOMER-DEVICE"}
            ]
            main.devices[:] = self.original_devices


    def test_customer_can_command_only_a_device_owned_by_their_customer_scope(self):
        own = copy.deepcopy(main.TEMPLATE)
        own.update({"device_id": "SAFE-001", "customer_id": "CUST-0891"})
        other = copy.deepcopy(main.TEMPLATE)
        other.update({"device_id": "SAFE-OTHER", "customer_id": "CUST-0002"})
        main.devices.extend([own, other])
        main.relay_state["SAFE-OTHER"] = {f"z{i}": False for i in range(1, 7)}
        client = main.app.test_client()
        with client.session_transaction() as session:
            session["username"] = "cust0891"
            session["cust_id"] = "CUST-0891"
        with patch.object(main, "_db_enabled", return_value=False):
            allowed = client.post("/api/command/set", json={
                "device_id": "SAFE-001", "zone": "z1", "state": True
            })
            denied = client.post("/api/command/set", json={
                "device_id": "SAFE-OTHER", "zone": "z1", "state": True
            })
        self.assertEqual(allowed.status_code, 202)
        self.assertEqual(allowed.get_json()["desired_state"], True)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json()["error"], "DEVICE_OUTSIDE_CUSTOMER_SCOPE")
        main.devices[:] = self.original_devices
        main.relay_state.pop("SAFE-OTHER", None)

    def test_dashboard_api_separates_customer_scope_and_reports_desired_relay_state(self):
        own = copy.deepcopy(main.TEMPLATE)
        own.update({"device_id": "SAFE-001", "customer_id": "CUST-0891"})
        other = copy.deepcopy(main.TEMPLATE)
        other.update({"device_id": "SAFE-OTHER", "customer_id": "CUST-0002"})
        main.devices[:] = [own, other]
        client = main.app.test_client()
        with client.session_transaction() as session:
            session["username"] = "cust0891"
            session["cust_id"] = "CUST-0891"
        with patch.object(main, "sync_safe_elec_device_registry"), \
             patch.object(main, "_load_safe_elec_relay_command_state", return_value={
                 "z1": True, "z2": False, "z3": False, "z4": False, "z5": False, "z6": False
             }):
            response = client.get("/api/devices")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual([item["device_id"] for item in payload], ["SAFE-001"])
        self.assertTrue(payload[0]["relay_command_state"]["z1"])
        main.devices[:] = self.original_devices



if __name__ == "__main__":
    unittest.main()
