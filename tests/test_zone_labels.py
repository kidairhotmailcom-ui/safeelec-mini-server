import unittest
from unittest.mock import Mock, patch

import main


class ZoneLabelApiTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        self.original_before_request = {
            key: list(callbacks) for key, callbacks in main.app.before_request_funcs.items()
        }
        main.app.before_request_funcs[None] = []

    def tearDown(self):
        main.app.before_request_funcs.clear()
        main.app.before_request_funcs.update(self.original_before_request)

    def login_as_customer(self, customer_id="CUST-0891"):
        with self.client.session_transaction() as session:
            session["username"] = "cust0891"
            session["cust_id"] = customer_id

    @patch("main._db_enabled", return_value=True)
    @patch("main.requests.get")
    def test_customer_can_read_its_saved_zone_labels(self, mock_get, _db_enabled):
        self.login_as_customer()
        response = Mock()
        response.json.return_value = [{"zone": "z1", "label": "ไฟหน้าร้าน"}]
        response.raise_for_status.return_value = None
        mock_get.return_value = response

        result = self.client.get("/api/zone-labels?customer_id=CUST-0891")

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["labels"], {"z1": "ไฟหน้าร้าน"})

    @patch("main._db_enabled", return_value=True)
    @patch("main.requests.post")
    def test_customer_can_save_zone_label_for_both_master_and_backup(self, mock_post, _db_enabled):
        self.login_as_customer()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = []
        mock_post.return_value = response

        result = self.client.post("/api/zone-labels", json={
            "customer_id": "CUST-0891", "zone": "z1", "label": "ไฟหน้าร้านใต้กันสาด"
        })

        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.get_json()["ok"])
        self.assertEqual(mock_post.call_args.kwargs["json"]["customer_id"], "CUST-0891")
        self.assertEqual(mock_post.call_args.kwargs["json"]["zone"], "z1")

    def test_customer_cannot_read_another_customer_zone_labels(self):
        self.login_as_customer()
        result = self.client.get("/api/zone-labels?customer_id=CUST-0002")
        self.assertEqual(result.status_code, 403)

    def test_zone_label_requires_a_valid_zone_and_nonempty_label(self):
        self.login_as_customer()
        with patch("main._db_enabled", return_value=True):
            invalid_zone = self.client.post("/api/zone-labels", json={
                "customer_id": "CUST-0891", "zone": "z7", "label": "ชื่อ"
            })
            empty_label = self.client.post("/api/zone-labels", json={
                "customer_id": "CUST-0891", "zone": "z1", "label": " "
            })
        self.assertEqual(invalid_zone.status_code, 400)
        self.assertEqual(empty_label.status_code, 400)


if __name__ == "__main__":
    unittest.main()
