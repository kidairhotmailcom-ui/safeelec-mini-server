import copy
import unittest
from unittest.mock import patch

import main


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class CustomerDashboardEntryTests(unittest.TestCase):
    def setUp(self):
        self.original_devices = copy.deepcopy(main.devices)
        device = copy.deepcopy(main.TEMPLATE)
        device.update({
            "device_id": "SAFE-001",
            "customer_id": "CUST-0891",
            "site_name": "อาคารหลัก",
            "province": "ขอนแก่น",
            "role": "MASTER",
        })
        other = copy.deepcopy(main.TEMPLATE)
        other.update({
            "device_id": "SAFE-OTHER",
            "customer_id": "CUST-0002",
            "site_name": "สาขาอื่น",
        })
        main.devices[:] = [device, other]
        self.client = main.app.test_client()
        with self.client.session_transaction() as session:
            session["username"] = "cust0891"
            session["cust_id"] = "CUST-0891"
            session["name"] = "ลูกค้า 0891"

    def tearDown(self):
        main.devices[:] = self.original_devices

    def _storage_patches(self):
        return (
            patch.object(main, "sync_safe_elec_device_registry"),
            patch.object(main, "_safe_elec_project_id", return_value="project-safe-elec"),
            patch.object(main, "_db_enabled", return_value=True),
        )

    def test_dashboard_hides_old_sensor_diagnostics_and_includes_customer_form(self):
        with patch.object(main, "sync_safe_elec_device_registry"):
            response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("แบบฟอร์มบันทึกข้อมูลของลูกค้า".encode("utf-8"), response.data)
        self.assertIn(b"/api/customer-entries", response.data)
        self.assertNotIn("📊 ตรวจสอบอุปกรณ์วัด".encode("utf-8"), response.data)
        self.assertNotIn("📈 ข้อมูลวัดและสถานะล่าสุด".encode("utf-8"), response.data)
        self.assertNotIn("📊 ข้อมูลเซ็นเซอร์ล่าสุด".encode("utf-8"), response.data)
        self.assertNotIn(b"UNKNOWN", response.data)

    def test_customer_can_save_entry_and_server_scopes_it_to_owned_device(self):
        saved = {
            "id": "entry-1",
            "title": "ตรวจพื้นที่",
            "entry_date": "2026-12-06",
            "value": "220",
            "unit": "V",
            "details": "บันทึกโดยลูกค้า",
            "created_at": "2026-12-06T10:00:00+07:00",
        }
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch(
            "main.requests.post", return_value=FakeResponse([saved])
        ) as post:
            response = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-001",
                "title": "ตรวจพื้นที่",
                "entry_date": "2026-12-06",
                "value": "220",
                "unit": "V",
                "details": "บันทึกโดยลูกค้า",
            })
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.get_json()["ok"])
        record = post.call_args.kwargs["json"]
        self.assertEqual(record["customer_id"], "CUST-0891")
        self.assertEqual(record["device_id"], "SAFE-001")
        self.assertEqual(record["project_id"], "project-safe-elec")

    def test_customer_cannot_save_entry_for_another_customer_device(self):
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch("main.requests.post") as post:
            response = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-OTHER",
                "title": "ข้อมูล",
                "entry_date": "2026-12-06",
            })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "DEVICE_OUTSIDE_CUSTOMER_SCOPE")
        post.assert_not_called()

    def test_customer_can_reload_persisted_entries_for_owned_device(self):
        rows = [{
            "id": "entry-1",
            "title": "ตรวจพื้นที่",
            "entry_date": "2026-12-06",
            "value": "220",
            "unit": "V",
            "details": "บันทึกโดยลูกค้า",
            "created_at": "2026-12-06T10:00:00+07:00",
        }]
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch(
            "main.requests.get", return_value=FakeResponse(rows)
        ) as get:
            response = self.client.get("/api/customer-entries?device_id=SAFE-001")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["entries"], rows)
        self.assertEqual(get.call_args.kwargs["params"]["customer_id"], "eq.CUST-0891")
        self.assertEqual(get.call_args.kwargs["params"]["device_id"], "eq.SAFE-001")

    def test_invalid_entry_date_is_rejected_before_database_write(self):
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch("main.requests.post") as post:
            response = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-001",
                "title": "ข้อมูล",
                "entry_date": "06/12/2026",
            })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "INVALID_ENTRY_DATE")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
