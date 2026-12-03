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
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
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
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \
             patch("main.requests.get", return_value=registry) as get:
            self.assertTrue(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))
        self.assertEqual(get.call_args.kwargs["params"]["installation_status"], "eq.installed")
        self.assertEqual(get.call_args.kwargs["params"]["project_id"], "eq.safe-project-42")

    def test_ota_authorization_fails_closed_for_retired_or_unregistered_device(self):
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \
             patch("main.requests.get", return_value=FakeResponse([])):
            self.assertFalse(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))

    def test_ota_authorization_fails_closed_when_registry_read_fails(self):
        import requests
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-DEVICE"}), \
             patch("main.requests.get", side_effect=requests.Timeout("timeout")):
            self.assertFalse(main._safe_elec_ota_device_authorized("SAFE-DEVICE"))

    def test_ota_authorization_cannot_accept_device_from_another_project(self):
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-A"), \
             patch.object(main, "_safe_elec_device_record", return_value=None), \
             patch("main.requests.get") as get:
            self.assertFalse(main._safe_elec_ota_device_authorized("SAFE-OTHER-PROJECT"))
        get.assert_not_called()


    def test_retired_and_unverified_devices_do_not_trigger_offline_alarms(self):
        for installation, summary in (("retired", "retired"), ("awaiting_installation", "awaiting_installation"), ("installed", "unavailable")):
            device = main.copy.deepcopy(main.TEMPLATE)
            device.update({"device_id": "SAFE-NONLIVE", "installation_status": installation,
                           "status_summary": summary, "is_online": False})
            with patch.object(main, "trigger_alert") as alert:
                main.check_all(device)
            alert.assert_not_called()
            self.assertEqual(device["status_summary"], summary)
            self.assertEqual(device["alert_level"], "normal")

    def test_registry_sync_paginates_and_replaces_stale_inventory(self):
        first_page = [{
            "device_id": f"SAFE-{i:04d}", "device_name": f"Panel {i}",
            "installation_status": "retired", "is_online": False,
            "last_seen": None, "last_payload": {},
        } for i in range(1000)]
        second_page = [{
            "device_id": "SAFE-LAST", "device_name": "Last panel",
            "installation_status": "awaiting_installation", "is_online": False,
            "last_seen": None, "last_payload": {},
        }]
        existing = [{"device_id": "STALE-UNREGISTERED"}]
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", existing), \
             patch("main.requests.get", side_effect=[
                 FakeResponse(first_page), FakeResponse(second_page)
             ]) as get:
            main.sync_safe_elec_device_registry()
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["params"]["offset"], "0")
        self.assertEqual(get.call_args_list[1].kwargs["params"]["offset"], "1000")
        self.assertEqual(len(existing), 1001)
        self.assertEqual(existing[0]["device_id"], "SAFE-0000")
        self.assertEqual(existing[-1]["device_id"], "SAFE-LAST")


    def test_registry_pagination_uses_content_range_when_server_caps_page_size(self):
        batches = [
            ([{"device_id": f"SAFE-{i:04d}"} for i in range(500)], {"Content-Range": "0-499/1200"}),
            ([{"device_id": f"SAFE-{i:04d}"} for i in range(500, 1000)], {"Content-Range": "500-999/1200"}),
            ([{"device_id": f"SAFE-{i:04d}"} for i in range(1000, 1200)], {"Content-Range": "1000-1199/1200"}),
        ]
        responses = [FakeResponse(rows, headers) for rows, headers in batches]
        with patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch("main.requests.get", side_effect=responses) as get:
            rows = main._safe_elec_fetch_registry_rows("safe-project-42")
        self.assertEqual(len(rows), 1200)
        self.assertEqual(get.call_count, 3)
        self.assertEqual([c.kwargs["params"]["offset"] for c in get.call_args_list], ["0", "500", "1000"])

    def test_retired_and_awaiting_installation_never_become_online(self):
        recent = main.datetime.now().astimezone().isoformat()
        rows = [
            {"device_id": "SAFE-RETIRED", "installation_status": "retired",
             "is_online": True, "last_seen": recent, "last_payload": {}},
            {"device_id": "SAFE-WAITING", "installation_status": "awaiting_installation",
             "is_online": True, "last_seen": recent, "last_payload": {}},
        ]
        existing = [{"device_id": "STALE-DEVICE"}]
        patch_response = Mock()
        patch_response.raise_for_status.return_value = None
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", existing), \
             patch("main.requests.get", return_value=FakeResponse(rows)), \
             patch("main.requests.patch", return_value=patch_response):
            main.sync_safe_elec_device_registry()
        self.assertEqual([d["device_id"] for d in existing], ["SAFE-RETIRED", "SAFE-WAITING"])
        self.assertFalse(existing[0]["is_online"])
        self.assertEqual(existing[0]["status_summary"], "retired")
        self.assertFalse(existing[1]["is_online"])
        self.assertEqual(existing[1]["status_summary"], "awaiting_installation")

    def test_telemetry_payload_cannot_override_registry_identity_or_installation(self):
        safe = main._safe_elec_normalize_telemetry_payload({
            "device_id": "SAFE-OTHER", "project_id": "other-project",
            "device_name": "Spoofed name", "installation_status": "installed",
            "site_name": "Spoofed site", "role": "MASTER", "is_online": True,
            "current_temp": "28.5", "humidity": "not-a-number",
            "wiring_fault": "true", "firmware_version": "v2.0",
        })
        self.assertEqual(safe, {"current_temp": 28.5, "firmware_version": "v2.0"})

    def test_online_refresh_does_not_revive_retired_or_awaiting_devices(self):
        retired = main.copy.deepcopy(main.TEMPLATE)
        retired.update({"device_id": "SAFE-RETIRED", "installation_status": "retired",
                        "last_seen": main.datetime.now(), "is_online": True})
        waiting = main.copy.deepcopy(main.TEMPLATE)
        waiting.update({"device_id": "SAFE-WAITING", "installation_status": "awaiting_installation",
                        "last_seen": main.datetime.now(), "is_online": True})
        with patch.object(main, "devices", [retired, waiting]), \
             patch.object(main, "_safe_elec_registry_available", True), \
             patch.object(main, "sync_safe_elec_device_registry"), \
             patch.object(main, "trigger_alert"):
            main.update_online()
        self.assertFalse(retired["is_online"])
        self.assertEqual(retired["status_summary"], "retired")
        self.assertFalse(waiting["is_online"])
        self.assertEqual(waiting["status_summary"], "awaiting_installation")




    def test_backup_bridge_accepts_any_registered_master_device_id(self):
        client = main.app.test_client()
        with patch.dict(main.DEVICE_TOKENS, {"SAFE-MASTER-02": "device-secret"}, clear=False), \
             patch.object(main, "_safe_elec_ota_device_authorized", return_value=True), \
             patch.object(main, "_jarvis_firmware_proxy", return_value=(None, 200, {"ok": True})) as proxy:
            response = client.get(
                "/api/jarvis/v1/firmware/backup/pending",
                query_string={"device_id": "SAFE-MASTER-02"},
                headers={"X-Device-Token": "device-secret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("device_id=SAFE-MASTER-02", proxy.call_args.args[1])

    def test_backup_bridge_claim_accepts_any_registered_master_device_id(self):
        client = main.app.test_client()
        with patch.dict(main.DEVICE_TOKENS, {"SAFE-MASTER-02": "device-secret"}, clear=False), \
             patch.object(main, "_safe_elec_ota_device_authorized", return_value=True), \
             patch.object(main, "_jarvis_firmware_proxy", return_value=(None, 200, {"ok": True})) as proxy:
            response = client.post(
                "/api/jarvis/v1/firmware/backup/claim",
                json={"device_id": "SAFE-MASTER-02", "update_id": "release_20261203"},
                headers={"X-Device-Token": "device-secret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(proxy.call_args.args[2]["device_id"], "SAFE-MASTER-02")

    def test_backup_bridge_requires_installed_master_role(self):
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_device_record", return_value={
                 "device_id": "SAFE-001", "installation_status": "installed"
             }), \
             patch("main.requests.get", return_value=FakeResponse([{
                 "device_id": "SAFE-001", "installation_status": "installed", "site_type": "backup"
             }])) as get:
            allowed = main._safe_elec_ota_device_authorized("SAFE-001", required_site_type="main")
        self.assertFalse(allowed)
        self.assertEqual(get.call_args.kwargs["params"]["site_type"], "eq.main")

    def test_ota_update_id_rejects_path_traversal_and_query_syntax(self):
        self.assertTrue(main._safe_elec_valid_update_id("9f4b1d7a-1234_abcd"))
        for value in ("../admin", "x/y", "a?b=c", "", None, "x" * 129):
            self.assertFalse(main._safe_elec_valid_update_id(value))


    def test_fleet_search_preserves_thai_combining_marks(self):
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch("main.requests.get", return_value=FakeResponse([], {"Content-Range": "0-0/0"})) as get:
            response = main.app.test_client().get(
                "/api/jarvis/v1/devices",
                query_string={"q": "ตู้ไฟฟ้า"},
                headers={"X-Jarvis-Integration-Token": "test-integration-token"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("ตู้ไฟฟ้า", get.call_args.kwargs["params"]["and"])

    def test_fleet_search_filter_cannot_inject_postgrest_operators(self):
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch("main.requests.get", return_value=FakeResponse([], {"Content-Range": "0-0/0"})) as get:
            response = main.app.test_client().get(
                "/api/jarvis/v1/devices?q=abc%29%2Cor%28project_id.eq.other&status=offline",
                headers={"X-Jarvis-Integration-Token": "test-integration-token"},
            )
        self.assertEqual(response.status_code, 200)
        params = get.call_args.kwargs["params"]
        self.assertNotIn("project_id.eq.other", params.get("and", ""))
        self.assertEqual(params["project_id"], "eq.safe-project-42")

    def test_environment_token_cannot_read_command_for_unregistered_device(self):
        with patch.dict(main.DEVICE_TOKENS, {"SAFE-UNKNOWN": "device-secret"}), \
             patch.object(main, "_safe_elec_device_record", return_value=None):
            response = main.app.test_client().get(
                "/api/device/command?device_id=SAFE-UNKNOWN",
                headers={"X-Device-Token": "device-secret"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "DEVICE_NOT_INSTALLED")




    def test_telemetry_identity_alias_cannot_redirect_an_authenticated_device(self):
        device = main.copy.deepcopy(main.TEMPLATE)
        device.update({"device_id": "SAFE-A", "installation_status": "installed"})
        with patch.dict(main.DEVICE_TOKENS, {"SAFE-A": "device-secret"}), \
             patch.object(main, "devices", [device]), \
             patch.object(main, "_safe_elec_device_record", return_value={
                 "device_id": "SAFE-A", "installation_status": "installed"
             }), \
             patch("main.persist_safe_elec_telemetry", return_value=True) as persist, \
             patch.object(main, "trigger_alert"):
            response = main.app.test_client().post(
                "/api/data",
                json={"device_id": "SAFE-A", "id": "SAFE-B", "temp": 27.5},
                headers={"X-Device-Token": "device-secret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["device_id"], "SAFE-A")
        self.assertEqual(persist.call_args.args[0], "SAFE-A")

    def test_device_command_rejects_registered_but_uninstalled_device(self):
        with patch.dict(main.DEVICE_TOKENS, {"SAFE-WAITING": "device-secret"}), \
             patch.object(main, "_safe_elec_device_record", return_value={
                 "device_id": "SAFE-WAITING", "installation_status": "awaiting_installation"
             }):
            response = main.app.test_client().get(
                "/api/device/command?device_id=SAFE-WAITING",
                headers={"X-Device-Token": "device-secret"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "DEVICE_NOT_INSTALLED")

    def test_malformed_json_body_does_not_crash_device_authentication(self):
        response = main.app.test_client().post("/api/data", json=["not", "an", "object"])
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "UNKNOWN_DEVICE")

    def test_cached_inventory_is_not_reported_online_when_registry_is_unavailable(self):
        device = main.copy.deepcopy(main.TEMPLATE)
        device.update({"device_id": "SAFE-CACHED", "installation_status": "installed",
                       "last_seen": main.datetime.now(), "is_online": True})
        with patch.object(main, "devices", [device]), \
             patch.object(main, "_safe_elec_registry_available", False), \
             patch.object(main, "sync_safe_elec_device_registry"), \
             patch.object(main, "trigger_alert"):
            main.update_online()
        self.assertFalse(device["is_online"])
        self.assertEqual(device["status_summary"], "unavailable")

    def test_dashboard_does_not_revive_retired_device_from_recent_telemetry(self):
        device = main.copy.deepcopy(main.TEMPLATE)
        device.update({"device_id": "SAFE-RETIRED", "installation_status": "retired",
                       "is_online": False})
        main._apply_dashboard_telemetry(device, {
            "received_at": main.datetime.now().astimezone().isoformat(),
            "payload": {"sens_temp": 28.0},
        })
        self.assertFalse(device["is_online"])
        self.assertEqual(device["status_summary"], "retired")
        self.assertEqual(device["telemetry_status"], "retired")



    def test_dashboard_telemetry_cannot_override_registry_identity(self):
        device = main.copy.deepcopy(main.TEMPLATE)
        device.update({"device_id": "SAFE-A", "device_name": "Main panel",
                       "site_name": "SITE-A", "role": "MASTER",
                       "installation_status": "installed", "is_online": False})
        main._apply_dashboard_telemetry(device, {
            "received_at": main.datetime.now().astimezone().isoformat(),
            "payload": {"device_name": "Spoofed", "site_name": "SITE-B",
                        "installation_status": "retired", "role": "BACKUP",
                        "current_temp": 29.5},
        })
        self.assertEqual(device["device_name"], "Main panel")
        self.assertEqual(device["site_name"], "SITE-A")
        self.assertEqual(device["role"], "MASTER")
        self.assertEqual(device["installation_status"], "installed")
        self.assertEqual(device["current_temp"], 29.5)

    def test_dashboard_marks_future_telemetry_timestamp_invalid(self):
        device = main.copy.deepcopy(main.TEMPLATE)
        device.update({"device_id": "SAFE-FUTURE", "installation_status": "installed"})
        future = (main.datetime.now().astimezone() + main.timedelta(hours=1)).isoformat()
        main._apply_dashboard_telemetry(device, {
            "received_at": future, "payload": {"sens_temp": 35.0}
        })
        self.assertFalse(device["is_online"])
        self.assertEqual(device["telemetry_status"], "invalid_timestamp")
        self.assertEqual(device["status_summary"], "offline")

    def test_offline_filter_includes_missing_and_future_heartbeat_rows(self):
        with patch.object(main, "JARVIS_INTEGRATION_TOKEN", "test-integration-token"), \
             patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "SUPABASE_URL", "https://supabase.invalid"), \
             patch("main.requests.get", return_value=FakeResponse([], {"Content-Range": "0-0/0"})) as get:
            response = main.app.test_client().get(
                "/api/jarvis/v1/devices?status=offline",
                headers={"X-Jarvis-Integration-Token": "test-integration-token"},
            )
        self.assertEqual(response.status_code, 200)
        params = get.call_args.kwargs["params"]
        self.assertIn("last_seen.is.null", params["and"])
        self.assertIn("last_seen.gt.", params["and"])
        self.assertEqual(params["project_id"], "eq.safe-project-42")



    def test_customer_cannot_download_global_admin_report(self):
        client = main.app.test_client()
        with patch.dict(main.app.config, {"SESSION_COOKIE_SECURE": False}), \
             patch("main.generate_excel_report") as report:
            with client.session_transaction() as sess:
                sess["username"] = "cust0891"
                sess["cust_id"] = "CUST-0891"
            response = client.get("/api/report-excel")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "ADMIN_REQUIRED")
        report.assert_not_called()


    def test_configured_login_password_requires_minimum_length(self):
        with patch.dict("os.environ", {"TEST_SHORT_PASSWORD": "123456", "TEST_STRONG_PASSWORD": "a-long-password"}):
            self.assertEqual(main._safe_elec_configured_password("TEST_SHORT_PASSWORD"), "")
            self.assertEqual(main._safe_elec_configured_password("TEST_STRONG_PASSWORD"), "a-long-password")

    def test_login_rejects_account_without_configured_password(self):
        user = {"password": "", "name": "Admin", "customer_id": "ALL"}
        with patch.dict(main.USER_DB, {"admin": user}):
            response = main.app.test_client().post(
                "/do_login", data={"username": "admin", "password": "123456"},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_default_session_signing_key_is_not_a_known_literal(self):
        self.assertNotEqual(main.app.secret_key, "SAFE-ELEC-2026-SECRET-KEY-CHANGE-ME-PLEASE")


    def test_unauthenticated_clients_cannot_read_device_commands_or_config(self):
        client = main.app.test_client()
        for path in (
            "/api/command?device_id=SAFE-001",
            "/api/config?device_id=SAFE-001",
            "/api/data?device_id=SAFE-001",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 401, path)

    def test_unauthenticated_clients_cannot_change_relay_state(self):
        response = main.app.test_client().post(
            "/api/command/set",
            json={"device_id": "SAFE-001", "zone": "z1", "state": False},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "OWNER_AUTHENTICATION_REQUIRED")

    def test_authenticated_owner_can_change_known_relay_state(self):
        client = main.app.test_client()
        with client.session_transaction() as sess:
            sess["username"] = "admin"
            sess["cust_id"] = "ALL"
        with patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-001", "installation_status": "installed"}), \
             patch.dict(main.relay_state, {"SAFE-001": {"z1": True}}, clear=False):
            response = client.post(
                "/api/command/set",
                json={"device_id": "SAFE-001", "zone": "z1", "state": False},
            )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["z1"])


    def test_customer_session_cannot_issue_global_relay_commands(self):
        client = main.app.test_client()
        with client.session_transaction() as sess:
            sess["username"] = "cust0891"
            sess["cust_id"] = "CUST-0891"
        with patch.object(main, "_safe_elec_device_record", return_value={"device_id": "SAFE-001"}):
            response = client.post(
                "/api/command/set",
                json={"device_id": "SAFE-001", "zone": "z1", "state": False},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "ADMIN_REQUIRED")

    def test_fleet_api_requires_a_user_session(self):
        response = main.app.test_client().get("/api/devices")
        self.assertEqual(response.status_code, 401)


    def test_login_rate_limits_repeated_failed_attempts(self):
        with patch.dict(main._LOGIN_FAILURES, {}, clear=True):
            client = main.app.test_client()
            for _ in range(main._LOGIN_MAX_FAILURES):
                response = client.post("/do_login", data={"username": "admin", "password": "wrong"})
                self.assertNotEqual(response.status_code, 429)
            response = client.post("/do_login", data={"username": "admin", "password": "wrong"})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json()["error"], "LOGIN_RATE_LIMITED")


    def test_session_secret_requires_at_least_32_characters(self):
        self.assertEqual(main._safe_elec_configured_secret("x" * 31), "")
        self.assertEqual(main._safe_elec_configured_secret("x" * 32), "x" * 32)

    def test_cors_origin_requires_exact_http_origin_without_wildcards(self):
        self.assertTrue(main._safe_elec_valid_origin("https://console.example.com"))
        self.assertTrue(main._safe_elec_valid_origin("http://localhost:3000"))
        for value in (
            "null", "*", "https://*.example.com", "http://public.example.com",
            "https://example.com/path", "https://user:pass@example.com",
            "javascript:alert(1)", "https://example.com?x=1",
        ):
            self.assertFalse(main._safe_elec_valid_origin(value), value)

    def test_registry_reads_native_devices_without_requiring_iot_mapping(self):
        rows = [{
            "device_id": "SAFE-NATIVE-DEVICE", "device_name": "Native panel",
            "installation_status": "installed", "customer_id": "CUSTOMER-1",
            "site_name": "Project device", "province": "Udon Thani",
            "site_type": "main", "is_online": False, "last_seen": None,
            "last_payload": {},
        }]
        scoped_devices = []
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", scoped_devices), \
             patch("main.requests.get", return_value=FakeResponse(rows)) as get:
            main.sync_safe_elec_device_registry()

        self.assertEqual(get.call_count, 1)
        self.assertIn("/safe_elec_devices", get.call_args.args[0])
        self.assertEqual(get.call_args.kwargs["params"]["project_id"], "eq.safe-project-42")
        self.assertEqual(len(scoped_devices), 1)
        self.assertEqual(scoped_devices[0]["device_id"], "SAFE-NATIVE-DEVICE")
        self.assertEqual(scoped_devices[0]["device_name"], "Native panel")

    def test_registry_failure_does_not_clear_existing_inventory(self):
        existing = [{"device_id": "SAFE-KEEP"}]
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch.object(main, "_safe_elec_registry_last_sync", 0), \
             patch.object(main, "devices", existing), \
             patch("main.requests.get", side_effect=main.requests.RequestException("db down")):
            main.sync_safe_elec_device_registry()
        self.assertEqual(existing, [{"device_id": "SAFE-KEEP"}])

    def test_device_credential_lookup_requires_active_safe_elec_project_and_device(self):
        response = FakeResponse([{"device_id": "SAFE-DEVICE", "token_hash": "hash", "is_active": True}])
        with patch.object(main, "_db_enabled", return_value=True), \
             patch.object(main, "_safe_elec_project_id", return_value="safe-project-42"), \
             patch("main.requests.get", side_effect=[
                 FakeResponse([{"device_id": "SAFE-DEVICE", "project_id": "safe-project-42", "installation_status": "installed"}]),
                 response,
             ]) as get:
            record = main._safe_elec_device_record("SAFE-DEVICE")

        self.assertEqual(record["device_id"], "SAFE-DEVICE")
        self.assertEqual(record["installation_status"], "installed")
        self.assertEqual(record["token_hash"], "hash")
        registry_params = get.call_args_list[0].kwargs["params"]
        self.assertEqual(registry_params["project_id"], "eq.safe-project-42")
        credential_params = get.call_args_list[1].kwargs["params"]
        self.assertEqual(credential_params["device_id"], "eq.SAFE-DEVICE")
        self.assertEqual(credential_params["is_active"], "eq.true")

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

    def test_registry_status_update_is_scoped_to_native_project_device(self):
        rows = [{
            "device_id": "SAFE-PROJECT-DEVICE",
            "device_name": "Native SAFE-ELEC device",
            "installation_status": "installed",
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
             patch("main.requests.get", return_value=FakeResponse(rows)) as get_request, \
             patch("main.requests.patch", return_value=patch_response) as patch_request:
            main.sync_safe_elec_device_registry()

        self.assertEqual(get_request.call_count, 1)
        self.assertEqual(get_request.call_args.kwargs["params"]["project_id"], "eq.safe-project-42")
        self.assertEqual(patch_request.call_count, 1)
        params = patch_request.call_args.kwargs["params"]
        self.assertEqual(params["device_id"], "eq.SAFE-PROJECT-DEVICE")
        self.assertEqual(params["project_id"], "eq.safe-project-42")


if __name__ == "__main__":
    unittest.main()
