import copy
import unittest

import main


class RelayControlTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        self.original_commands = copy.deepcopy(main.relay_state)
        self.original_before_request = {
            key: list(callbacks)
            for key, callbacks in main.app.before_request_funcs.items()
        }
        # Keep unrelated periodic dashboard/alert hooks out of isolated route tests.
        main.app.before_request_funcs[None] = []
        for device_id in main.relay_state:
            for zone in main.relay_state[device_id]:
                main.relay_state[device_id][zone] = False

    def tearDown(self):
        main.relay_state.clear()
        main.relay_state.update(self.original_commands)
        main.app.before_request_funcs.clear()
        main.app.before_request_funcs.update(self.original_before_request)

    def login(self, username="admin", customer_id="ALL"):
        with self.client.session_transaction() as session:
            session["username"] = username
            session["cust_id"] = customer_id

    def test_command_write_requires_login(self):
        response = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z1", "state": True},
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(main.relay_state["SAFE-001"]["z1"])

    def test_command_write_requires_owner_scope(self):
        self.login(username="customer", customer_id="CUST-0891")
        response = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z1", "state": True},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(main.relay_state["SAFE-001"]["z1"])

    def test_explicit_on_off_changes_only_requested_device_and_zone(self):
        self.login()
        on_response = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z3", "state": True},
        )
        self.assertEqual(on_response.status_code, 202)
        self.assertTrue(on_response.get_json()["desired_state"])
        self.assertFalse(on_response.get_json()["hardware_acknowledged"])
        self.assertTrue(main.relay_state["SAFE-001"]["z3"])
        self.assertFalse(main.relay_state["SAFE-001"]["z2"])
        self.assertFalse(main.relay_state["SAFE-001-BAK"]["z3"])

        off_response = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z3", "state": False},
        )
        self.assertEqual(off_response.status_code, 202)
        self.assertFalse(main.relay_state["SAFE-001"]["z3"])
        self.assertFalse(main.relay_state["SAFE-001-BAK"]["z3"])

    def test_invalid_zone_device_and_non_boolean_state_are_rejected(self):
        self.login()
        invalid_state = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z1", "state": "false"},
        )
        self.assertEqual(invalid_state.status_code, 400)
        invalid_zone = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z7", "state": True},
        )
        self.assertEqual(invalid_zone.status_code, 400)
        invalid_device = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-UNKNOWN", "zone": "z1", "state": True},
        )
        self.assertEqual(invalid_device.status_code, 404)

    def test_per_zone_firmware_state_and_gpio_readback_are_mapped_independently(self):
        device = copy.deepcopy(main.TEMPLATE)
        main._apply_relay_telemetry(
            device,
            {
                "z_state_1": True,
                "z_gpio_level_1": "HIGH",
                "z_state_4": False,
                "z_gpio_level_4": "LOW",
            },
        )
        self.assertIs(device["relay_state"]["z1"], True)
        self.assertEqual(device["relay_gpio_levels"]["z1"], "HIGH")
        self.assertIs(device["relay_state"]["z4"], False)
        self.assertEqual(device["relay_gpio_levels"]["z4"], "LOW")
        self.assertIsNone(device["relay_state"]["z2"])
        self.assertIsNone(device["relay_gpio_levels"]["z2"])

    def test_dashboard_uses_explicit_on_off_buttons_and_no_toggle(self):
        self.login()
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("setRelay(", html)
        self.assertNotIn("toggleRelay(", html)
        self.assertIn("UNKNOWN", html)

    def test_missing_or_stale_telemetry_never_claims_a_confirmed_relay_state(self):
        device = copy.deepcopy(main.TEMPLATE)
        main._apply_relay_telemetry(device, {"z_state_1": True, "z_gpio_level_1": "HIGH"})
        main._clear_relay_telemetry(device)
        self.assertTrue(all(value is None for value in device["relay_state"].values()))
        self.assertTrue(all(value is None for value in device["relay_gpio_levels"].values()))


if __name__ == "__main__":
    unittest.main()
