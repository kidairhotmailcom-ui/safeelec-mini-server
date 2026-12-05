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


class CustomerDashboardZoneTests(unittest.TestCase):
    def setUp(self):
        self.original_devices = copy.deepcopy(main.devices)
        master = copy.deepcopy(main.TEMPLATE)
        master.update({
            "device_id": "SAFE-001",
            "customer_id": "CUST-0891",
            "site_name": "อาคารหลัก",
            "province": "ขอนแก่น",
            "role": "MASTER",
        })
        backup = copy.deepcopy(main.TEMPLATE)
        backup.update({
            "device_id": "SAFE-001-BAK",
            "customer_id": "CUST-0891",
            "site_name": "อาคารหลัก",
            "province": "ขอนแก่น",
            "role": "BACKUP",
        })
        other = copy.deepcopy(main.TEMPLATE)
        other.update({
            "device_id": "SAFE-OTHER",
            "customer_id": "CUST-0002",
            "site_name": "สาขาอื่น",
        })
        main.devices[:] = [master, backup, other]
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

    def test_dashboard_uses_same_editable_six_zone_form_for_master_and_backup(self):
        with patch.object(main, "sync_safe_elec_device_registry"):
            response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        body = response.data.decode("utf-8")
        self.assertIn("customer-zone-form", body)
        self.assertIn("[1,2,3,4,5,6]", body)
        self.assertIn("saveCustomerEntry", body)
        self.assertNotIn("คำสั่งหน้าเว็บ:", body)
        self.assertNotIn("บอร์ดอ่าน GPIO", body)
        self.assertNotIn("เครื่องมือควบคุมรีเลย์", body)

    def test_customer_can_save_and_edit_zone_records_for_master_and_backup(self):
        saved = [{
            "id": "entry-1",
            "zone_id": "z1",
            "title": "ไฟหน้าร้านใต้กันสาด",
            "entry_date": "2026-12-06",
            "value": "ตรวจแล้ว",
            "unit": "",
            "details": "บันทึกโดยลูกค้า",
        }]
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch(
            "main.requests.post", return_value=FakeResponse(saved)
        ) as post:
            for device_id in ("SAFE-001", "SAFE-001-BAK"):
                response = self.client.post("/api/customer-entries", json={
                    "device_id": device_id,
                    "zone_id": "z1",
                    "title": "ไฟหน้าร้านใต้กันสาด",
                    "entry_date": "2026-12-06",
                    "value": "ตรวจแล้ว",
                    "unit": "",
                    "details": "บันทึกโดยลูกค้า",
                })
                self.assertEqual(response.status_code, 200)
                record = post.call_args.kwargs["json"]
                self.assertEqual(record["device_id"], device_id)
                self.assertEqual(record["zone_id"], "z1")
                self.assertEqual(record["customer_id"], "CUST-0891")
                self.assertEqual(post.call_args.kwargs["params"]["on_conflict"],
                                 "project_id,customer_id,device_id,zone_id")
        self.assertEqual(post.call_count, 2)

    def test_customer_cannot_save_another_customer_device(self):
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch("main.requests.post") as post:
            response = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-OTHER",
                "zone_id": "z1",
                "title": "ข้อมูล",
                "entry_date": "2026-12-06",
            })
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "DEVICE_OUTSIDE_CUSTOMER_SCOPE")
        post.assert_not_called()

    def test_customer_can_reload_six_zone_records_for_owned_backup(self):
        rows = [{
            "id": "entry-1",
            "zone_id": "z6",
            "title": "ไฟข้างร้าน",
            "entry_date": "2026-12-06",
            "value": "บันทึก",
            "unit": "",
            "details": "",
        }]
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch(
            "main.requests.get", return_value=FakeResponse(rows)
        ) as get:
            response = self.client.get("/api/customer-entries?device_id=SAFE-001-BAK")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["entries"], rows)
        self.assertEqual(get.call_args.kwargs["params"]["customer_id"], "eq.CUST-0891")
        self.assertEqual(get.call_args.kwargs["params"]["device_id"], "eq.SAFE-001-BAK")
        self.assertEqual(get.call_args.kwargs["params"]["limit"], "6")

    def test_invalid_zone_and_date_are_rejected_before_database_write(self):
        sync, project, enabled = self._storage_patches()
        with sync, project, enabled, patch("main.requests.post") as post:
            bad_zone = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-001",
                "zone_id": "z7",
                "title": "ข้อมูล",
                "entry_date": "2026-12-06",
            })
            bad_date = self.client.post("/api/customer-entries", json={
                "device_id": "SAFE-001",
                "zone_id": "z1",
                "title": "ข้อมูล",
                "entry_date": "06/12/2026",
            })
        self.assertEqual(bad_zone.status_code, 400)
        self.assertEqual(bad_zone.get_json()["error"], "INVALID_ZONE_ID")
        self.assertEqual(bad_date.status_code, 400)
        self.assertEqual(bad_date.get_json()["error"], "INVALID_ENTRY_DATE")
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
