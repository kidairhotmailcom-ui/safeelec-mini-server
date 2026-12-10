import copy
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class RelayControlTests(unittest.TestCase):
    def setUp(self):
        self.client = main.app.test_client()
        self.original_commands = copy.deepcopy(main.relay_state)
        self.original_command_queue = copy.deepcopy(main.relay_command_queue)
        self.original_device_token_validator = main._safe_elec_token_valid
        self.test_device_tokens = {
            "SAFE-001": "test-token-master",
            "SAFE-001-BAK": "test-token-backup",
        }
        self.original_device_controls = {
            d["device_id"]: (d.get("in_control"), d.get("safety_lock"))
            for d in main.devices
        }
        main._safe_elec_token_valid = lambda device_id, token: (
            self.test_device_tokens.get(device_id) == token
        )
        main.relay_command_queue = {device_id: [] for device_id in main.relay_state}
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
        main.relay_command_queue.clear()
        main.relay_command_queue.update(self.original_command_queue)
        main._safe_elec_token_valid = self.original_device_token_validator
        for device in main.devices:
            if device["device_id"] in self.original_device_controls:
                device["in_control"], device["safety_lock"] = self.original_device_controls[device["device_id"]]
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

    def test_command_write_rejects_device_outside_owner_scope(self):
        foreign_device_id = "SAFE-TEST-OTHER-TENANT"
        foreign_device = copy.deepcopy(main.TEMPLATE)
        foreign_device.update({
            "device_id": foreign_device_id,
            "customer_id": "CUST-0002",
        })
        main.devices.append(foreign_device)
        main.relay_state[foreign_device_id] = {
            f"z{i}": False for i in range(1, 7)
        }
        try:
            self.login(username="customer", customer_id="CUST-0891")
            response = self.client.post(
                "/api/command/set",
                json={"device_id": foreign_device_id, "zone": "z1", "state": True},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(
                response.get_json()["error"],
                "DEVICE_OUTSIDE_CUSTOMER_SCOPE",
            )
            self.assertFalse(main.relay_state[foreign_device_id]["z1"])
        finally:
            main.devices[:] = [
                device for device in main.devices
                if device.get("device_id") != foreign_device_id
            ]
            main.relay_state.pop(foreign_device_id, None)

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
        self.assertIn('data-device-id="SAFE-001"', html)
        self.assertIn('data-state="true"', html)
        self.assertIn('data-state="false"', html)
        self.assertIn("relayButton.dataset.deviceId", html)
        self.assertIn("relayButton.dataset.zone", html)
        self.assertIn("relayButton.dataset.state === 'true'", html)
        self.assertNotIn('onclick="setRelay(', html)
        self.assertNotIn("toggleRelay(", html)
        self.assertNotIn("UNKNOWN", html)
        self.assertNotIn("Firmware", html)
        self.assertNotIn("GPIO11", html)
        self.assertIn("zone-label-input", html)
        self.assertIn("บันทึกชื่อโซน", html)
        self.assertIn("relayUiState", html)
        self.assertIn("device.last_seen", html)
        self.assertIn("รับคำสั่งเข้าคิวแล้ว", html)
        self.assertNotIn("await load();", html)

    def test_missing_or_stale_telemetry_never_claims_a_confirmed_relay_state(self):
        device = copy.deepcopy(main.TEMPLATE)
        main._apply_relay_telemetry(device, {"z_state_1": True, "z_gpio_level_1": "HIGH"})
        main._clear_relay_telemetry(device)
        self.assertTrue(all(value is None for value in device["relay_state"].values()))
        self.assertTrue(all(value is None for value in device["relay_gpio_levels"].values()))



    def test_database_enabled_command_is_persisted_without_claiming_hardware_ack(self):
        self.login()
        response_row = [{"id": "command-123"}]
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-001"}), \
             patch("main.requests.post", return_value=type("Response", (), {
                 "raise_for_status": lambda self: None,
                 "json": lambda self: response_row,
             })()) as post:
            response = self.client.post(
                "/api/command/set",
                json={"device_id": "SAFE-001", "zone": "z2", "state": True},
            )

        self.assertEqual(response.status_code, 202)
        body = response.get_json()
        self.assertEqual(body["command_id"], "command-123")
        self.assertEqual(body["persistence"], "database")
        self.assertFalse(body["hardware_acknowledged"])
        self.assertEqual(post.call_args.kwargs["json"]["command_payload"], {
            "zone": "z2", "state": True
        })
        self.assertEqual(post.call_args.kwargs["json"]["command_type"], "relay_zone")
        self.assertEqual(post.call_args.kwargs["json"]["status"], "pending")

    def test_database_command_snapshot_uses_latest_desired_state_per_zone(self):
        rows = [
            {"command_payload": {"zone": "z3", "state": True}},
            {"command_payload": {"zone": "z1", "state": True}},
            {"command_payload": {"zone": "z3", "state": False}},
        ]
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: rows,
        })()
        with patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get", return_value=response) as get:
            state = main._load_safe_elec_relay_command_state("SAFE-001")

        self.assertTrue(state["z1"])
        self.assertTrue(state["z3"])
        self.assertFalse(state["z2"])
        self.assertEqual(get.call_args.kwargs["params"]["device_id"], "eq.SAFE-001")
        self.assertEqual(get.call_args.kwargs["params"]["command_type"], "eq.relay_zone")

    def test_pending_command_api_returns_one_zone_only(self):
        rows = [
            {"id": "cmd-z2", "command_payload": {"zone": "z2", "state": True}, "created_at": "2026-12-06T10:00:00Z"},
            {"id": "cmd-z5", "command_payload": {"zone": "z5", "state": True}, "created_at": "2026-12-06T10:00:01Z"},
        ]
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: rows,
        })()
        next(d for d in main.devices if d["device_id"] == "SAFE-001")["in_control"] = True
        with patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get", return_value=response) as get:
            result = self.client.get(
                "/api/command?device_id=SAFE-001",
                headers={"X-Device-Token": "test-token-master"},
            )

        self.assertEqual(result.status_code, 200)
        body = result.get_json()
        self.assertEqual(body["command"], {"id": "cmd-z2", "zone": "z2", "state": True})
        self.assertNotIn("z1", body)
        self.assertNotIn("z2", body)
        self.assertEqual(get.call_args.kwargs["params"]["status"], "eq.pending")
        self.assertTrue(get.call_args.kwargs["params"]["created_at"].startswith("gte."))
        self.assertEqual(get.call_args.kwargs["params"]["order"], "created_at.desc")

    def test_memory_mode_command_queue_delivers_only_requested_zone(self):
        self.login()
        next(d for d in main.devices if d["device_id"] == "SAFE-001")["in_control"] = True
        response = self.client.post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z4", "state": True},
        )
        self.assertEqual(response.status_code, 202)
        command_response = self.client.get(
            "/api/command?device_id=SAFE-001",
            headers={"X-Device-Token": "test-token-master"},
        )
        self.assertEqual(command_response.status_code, 200)
        self.assertEqual(command_response.get_json()["command"]["zone"], "z4")
        self.assertIs(command_response.get_json()["command"]["state"], True)
        self.assertIsNone(self.client.get(
            "/api/command?device_id=SAFE-001",
            headers={"X-Device-Token": "test-token-master"},
        ).get_json()["command"])

    def test_relay_command_is_acknowledged_only_after_matching_board_telemetry(self):
        pending = [
            {"id": "match", "command_payload": {"zone": "z1", "state": True}},
            {"id": "mismatch", "command_payload": {"zone": "z2", "state": True}},
            {"id": "gpio-mismatch", "command_payload": {"zone": "z3", "state": False}},
        ]
        get_response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: pending,
        })()
        patch_response = type("Response", (), {
            "raise_for_status": lambda self: None,
        })()
        with patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get", return_value=get_response), \
             patch("main.requests.patch", return_value=patch_response) as patch_request:
            main._acknowledge_safe_elec_relay_commands(
                "SAFE-001", {
                    "z_state_1": True, "z_gpio_level_1": "HIGH",
                    "z_state_2": False, "z_gpio_level_2": "LOW",
                    "z_state_3": False, "z_gpio_level_3": "HIGH",
                },
                main.datetime.now().astimezone(),
            )

        self.assertEqual(patch_request.call_count, 1)
        self.assertEqual(patch_request.call_args.kwargs["params"]["id"], "eq.match")
        self.assertEqual(patch_request.call_args.kwargs["json"]["status"], "acknowledged")


    def test_command_poll_requires_matching_device_token(self):
        with patch.object(main, "_safe_elec_token_valid", return_value=False):
            missing = self.client.get("/api/device/command?device_id=SAFE-001")
            wrong = self.client.get(
                "/api/device/command?device_id=SAFE-001",
                headers={"X-Device-Token": "test-token-backup"},
            )
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)

    def test_master_and_backup_command_queues_are_isolated(self):
        main.relay_command_queue["SAFE-001"].append({
            "id": "master-z1", "zone": "z1", "state": True,
        })
        main.relay_command_queue["SAFE-001-BAK"].append({
            "id": "backup-z4", "zone": "z4", "state": True,
        })
        next(d for d in main.devices if d["device_id"] == "SAFE-001")["in_control"] = True
        next(d for d in main.devices if d["device_id"] == "SAFE-001-BAK")["in_control"] = True
        master = self.client.get(
            "/api/device/command?device_id=SAFE-001",
            headers={"X-Device-Token": "test-token-master"},
        ).get_json()
        backup = self.client.get(
            "/api/device/command?device_id=SAFE-001-BAK",
            headers={"X-Device-Token": "test-token-backup"},
        ).get_json()
        self.assertEqual(master["device_id"], "SAFE-001")
        self.assertEqual(master["command"]["id"], "master-z1")
        self.assertEqual(backup["device_id"], "SAFE-001-BAK")
        self.assertEqual(backup["command"]["id"], "backup-z4")

    def test_master_and_backup_firmware_use_same_authenticated_single_zone_protocol(self):
        root = Path(__file__).resolve().parents[1]
        firmware_paths = (
            root / "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            root / "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        )
        for path in firmware_paths:
            source = path.read_text(encoding="utf-8")
            self.assertIn("COMMAND_CHECK_INTERVAL = 750", source)
            self.assertIn('http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN)', source)
            self.assertIn('"/api/device/command?device_id="', source)
            self.assertIn('doc["device_id"]', source)
            self.assertIn('command["id"]', source)
            self.assertIn("pendingCommandId[zoneIndex]", source)
            self.assertIn("lastQueuedCommandId[zoneIndex]", source)
            self.assertIn("relayTelemetryForce = true", source)
            self.assertNotIn("if (!IS_MAIN_DEVICE && !systemState.iAmInControl) return;", source)


    def test_standby_device_can_receive_off_but_waits_for_authority_before_on(self):
        main.relay_command_queue["SAFE-001-BAK"].extend([
            {"id": "backup-on", "zone": "z1", "state": True},
            {"id": "backup-off", "zone": "z2", "state": False},
        ])
        backup_device = next(d for d in main.devices if d["device_id"] == "SAFE-001-BAK")
        backup_device["in_control"] = False
        standby = self.client.get(
            "/api/device/command?device_id=SAFE-001-BAK&allow_on=true",
            headers={"X-Device-Token": "test-token-backup"},
        ).get_json()
        self.assertEqual(standby["command"]["id"], "backup-off")
        backup_device["in_control"] = True
        active = self.client.get(
            "/api/device/command?device_id=SAFE-001-BAK&allow_on=true",
            headers={"X-Device-Token": "test-token-backup"},
        ).get_json()
        self.assertEqual(active["command"]["id"], "backup-on")

    def test_latest_pending_command_supersedes_older_command_for_same_zone(self):
        rows = [
            {"id": "new-z1-off", "command_payload": {"zone": "z1", "state": False}, "created_at": "2026-12-07T12:00:02Z"},
            {"id": "old-z1-on", "command_payload": {"zone": "z1", "state": True}, "created_at": "2026-12-07T12:00:01Z"},
            {"id": "z2-on", "command_payload": {"zone": "z2", "state": True}, "created_at": "2026-12-07T12:00:03Z"},
            {"id": "z3-off", "command_payload": {"zone": "z3", "state": False}, "created_at": "2026-12-07T12:00:00Z"},
        ]
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: rows,
        })()
        with patch.object(main, "_db_enabled", return_value=True), \
             patch("main.requests.get", return_value=response):
            command = main._load_next_safe_elec_relay_command("SAFE-001", allow_on=False)
        self.assertEqual(command, {"id": "z3-off", "zone": "z3", "state": False})


    def test_legacy_command_poll_remains_available_without_token(self):
        response = self.client.get("/api/command?device_id=SAFE-001")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["device_id"], "SAFE-001")
        self.assertIsNone(response.get_json()["command"])


    def test_legacy_poll_gates_on_by_server_reported_control_and_safety(self):
        device = next(d for d in main.devices if d["device_id"] == "SAFE-001")
        main.relay_command_queue["SAFE-001"].append({
            "id": "legacy-on", "zone": "z1", "state": True,
        })
        device["in_control"] = False
        standby = self.client.get("/api/command?device_id=SAFE-001").get_json()
        self.assertIsNone(standby["command"])
        device["in_control"] = True
        device["safety_lock"] = True
        locked = self.client.get("/api/command?device_id=SAFE-001").get_json()
        self.assertIsNone(locked["command"])
        device["safety_lock"] = False
        active = self.client.get("/api/command?device_id=SAFE-001").get_json()
        self.assertEqual(active["command"]["id"], "legacy-on")

    def test_alert_worker_is_not_abandoned_during_interpreter_shutdown(self):
        device = {"device_id": "SAFE-001", "alert_level": "offline"}
        worker = type("Worker", (), {"start": lambda self: None})()
        with patch.object(main, "should_send_alert", return_value=True), \
             patch.object(main, "build_alert_message", return_value="alert"), \
             patch.object(main.threading, "Thread", return_value=worker) as thread_factory:
            main.trigger_alert(device)

        self.assertFalse(thread_factory.call_args.kwargs["daemon"])
        self.assertTrue(device["_alert_sending"])

if __name__ == "__main__":
    unittest.main()
