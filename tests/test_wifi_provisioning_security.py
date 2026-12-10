from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WifiProvisioningSecurityTests(unittest.TestCase):
    def test_master_and_backup_use_device_scoped_setup_passwords(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", source)
            self.assertIn('setupApSsid = String("SAFE-ELEC-SETUP-") + String(DEVICE_ID);', source)
            self.assertIn("WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str())", source)
            self.assertIn('wifiPreferences.putString("apkey", setupApPass)', source)
            self.assertIn("setup credential could not be persisted to NVS", source)
            self.assertIn("void wifiProvisioningTick()", source)
            self.assertIn("WiFi.softAPdisconnect(true)", source)
            self.assertIn("provisioningApActive=false", source)
            self.assertIn("wifiProvisioningTick();", source[source.rfind("void loop()"):])
            self.assertIn("Router connection timed out", source)


    def test_v42_r2_pair_uses_independent_wifi_recovery_and_board_uart_labels(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn('"V4.2-R2-MAIN" : "V4.2-R2-BACKUP"', source)
            self.assertIn("const unsigned long now = millis();", source)
            self.assertIn("status == WL_CONNECTED && hasDhcpAddress", source)
            self.assertIn("now - lastTry >= 15000UL", source)
            self.assertIn("WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());", source)
            self.assertIn("INTERBOARD_UART_TX_PIN TX", source)
            self.assertIn("INTERBOARD_UART_RX_PIN RX", source)
            self.assertNotIn("GPIO43", source)
            self.assertNotIn("GPIO44", source)

    def test_master_keeps_existing_nvs_setup_password_when_direct_build_has_no_vault_secret(self):
        source = (ROOT / "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino").read_text(encoding="utf-8")
        setup = source[source.index("void startWifiProvisioningAP()"):source.index("bool authorizeWifiSetup()")]
        normalized_source = "".join(source.split())
        self.assertIn('setupApPass=wifiPreferences.getString("apkey","");', normalized_source)
        self.assertIn("const String compiledSetupPass = String(SAFE_ELEC_SETUP_AP_PASSWORD);", setup)
        self.assertIn("if (compiledSetupPass.length() >= 24) setupApPass = compiledSetupPass;", setup)
        self.assertLess(setup.index("compiledSetupPass.length() >= 24"), setup.index("if (setupApPass.length() < 24)"))
        self.assertNotIn('setupApPass = String(SAFE_ELEC_SETUP_AP_PASSWORD);', setup)

    def test_backup_keeps_existing_nvs_setup_password_when_direct_build_has_no_vault_secret(self):
        source = (ROOT / "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino").read_text(encoding="utf-8")
        setup = source[source.index("void startWifiProvisioningAP()"):source.index("bool authorizeWifiSetup()")]
        normalized_source = "".join(source.split())
        self.assertIn('setupApPass=wifiPreferences.getString("apkey","");', normalized_source)
        self.assertIn("const String compiledSetupPass = String(SAFE_ELEC_SETUP_AP_PASSWORD);", setup)
        self.assertIn("if (compiledSetupPass.length() >= 24) setupApPass = compiledSetupPass;", setup)
        self.assertLess(setup.index("compiledSetupPass.length() >= 24"), setup.index("if (setupApPass.length() < 24)"))
        self.assertNotIn('setupApPass = String(SAFE_ELEC_SETUP_AP_PASSWORD);', setup)

    def test_router_credentials_are_saved_per_device_and_never_added_to_cloud_config_sync(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            normalized = "".join(source.split())
            self.assertIn('wifiPreferences.getString("ssid","")', normalized)
            self.assertIn('wifiPreferences.getString("pass","")', normalized)
            self.assertIn('wifiPreferences.putString("ssid",ssid)', normalized)
            self.assertIn('wifiPreferences.putString("pass",pass)', normalized)
            self.assertIn('wifiSsidRuntime=ssid;wifiPassRuntime=pass;', normalized)
            self.assertIn('WiFi.begin(wifiSsidRuntime.c_str(),wifiPassRuntime.c_str());', normalized)
            sync = source[source.index("void syncConfigFromCloud()"):source.index("void sendCloudStatus()")]
            self.assertNotIn("wifiSsidRuntime", sync)
            self.assertNotIn("wifiPassRuntime", sync)
            self.assertNotIn('doc["ssid"]', sync)
            self.assertNotIn('doc["pass"]', sync)

    def test_wifi_setup_page_reports_local_saved_and_live_status_without_exposing_secrets(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            start = source.index("void handleWifiSetupPage()")
            end = source.index("bool wifiSetupConnectPending", start)
            page = source[start:end]
            self.assertIn("wifiCredentialsLoaded", page)
            self.assertIn("Router credentials: saved on this device", page)
            self.assertIn("Router credentials: not saved", page)
            self.assertIn("Router connection: connected", page)
            self.assertIn("Router connection: not connected", page)
            self.assertIn("WiFi.localIP().toString()", page)
            self.assertIn("WiFi.RSSI()", page)
            self.assertIn("autocomplete='new-password'", page)
            self.assertNotIn("wifiPassRuntime", page)
            self.assertNotIn("setupApPass", page)
            self.assertNotIn('name="pass" value=', page)

    def test_master_and_backup_bootstrap_missing_nvs_from_protected_build_wifi_credentials(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("#define SAFE_ELEC_WIFI_SSID", source)
            self.assertIn("#define SAFE_ELEC_WIFI_PASS", source)
            connect = source[source.index("void connectProvisionedWiFi()"):source.index("// SAFE-ELEC local discovery")]
            router_attempt = source[source.index("bool tryRouterWiFi("):source.index("void startWifiProvisioningAP()")]
            recovery = source[source.index("void wifiTick()"):source.index("// ==============================================================" , source.index("void wifiTick()"))]
            self.assertIn("String(SAFE_ELEC_WIFI_SSID)", connect)
            self.assertIn("String(SAFE_ELEC_WIFI_PASS)", connect)
            self.assertIn('wifiPreferences.putString("ssid", ssid)', source)
            self.assertIn('wifiPreferences.putString("pass", pass)', source)
            self.assertIn('tryRouterWiFi(wifiSsidRuntime, wifiPassRuntime, "saved device")', connect)
            self.assertIn('tryRouterWiFi(buildSsid, buildPass, "protected build")', connect)
            self.assertIn("WiFi.begin(ssid.c_str(), pass.c_str());", router_attempt)
            self.assertIn("WiFi.localIP().toString()", router_attempt)
            self.assertIn("WiFi.gatewayIP().toString()", router_attempt)
            self.assertIn("WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());", recovery)
            self.assertIn("now - lastTry >= 15000UL", recovery)
            self.assertLess(connect.index('"saved device"'), connect.index('"protected build"'))
            self.assertNotIn("Winwin_2.4G", source)

    def test_setup_password_is_not_logged_or_shown_on_oled(self):
        for relative in (
            "firmware-source/SAFE-ELEC-MAIN/SAFE-ELEC-MAIN.ino",
            "firmware-source/SAFE-ELEC-BACKUP/SAFE-ELEC-BACKUP.ino",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertNotIn("[WiFi-SETUP] Password:", source)
            setup = source[source.index("void startWifiProvisioningAP()"):source.index("bool authorizeWifiSetup()")]
            self.assertNotIn("setupApPass.c_str()", setup.replace(
                "WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str())", ""
            ))

    def test_build_injects_setup_credentials_from_jarvis_and_pr_builds_never_stage_private_storage(self):
        script = (ROOT / "scripts/ci-compile-firmware.sh").read_text(encoding="utf-8")
        pipeline = (ROOT / ".buildkite/pipeline.yml").read_text(encoding="utf-8")
        validator = (ROOT / "scripts/validate-jarvis-firmware-credentials.py").read_text(encoding="utf-8")
        self.assertIn("master_setup_ap_password", validator)
        self.assertIn("backup_setup_ap_password", validator)
        self.assertIn("SAFE_ELEC_SETUP_AP_PASSWORD", script)
        self.assertNotIn("Stage BACKUP then MASTER in JARVIS Private Storage", pipeline)

        pr_step_start = pipeline.index('key: "firmware-compile-pr"')
        trusted_step_start = pipeline.index('key: "firmware-compile"', pr_step_start + 1)
        pr_step = pipeline[pr_step_start:trusted_step_start]
        trusted_main_step = pipeline[trusted_step_start:]

        self.assertIn('build.branch != "main"', pr_step)
        self.assertNotIn("scripts/upload-firmware-to-jarvis.sh", pr_step)
        self.assertNotIn("buildkite-agent oidc request-token", pr_step)
        self.assertIn('if: build.pull_request.id == null && build.branch == "main"', trusted_main_step)
        self.assertIn("scripts/upload-firmware-to-jarvis.sh", trusted_main_step)

    def test_production_credential_validator_fails_closed(self):
        import json
        import subprocess
        import sys
        import tempfile

        validator = ROOT / "scripts/validate-jarvis-firmware-credentials.py"
        valid = {
            "ok": True,
            "credential_authority": "jarvis_vault",
            "web_credential_authority": "jarvis_vault",
            "master_device_token": "M" * 40,
            "backup_device_token": "B" * 40,
            "master_web_user": "safe-owner",
            "master_web_password": "W" * 40,
            "backup_web_user": "safe-backup",
            "backup_web_password": "X" * 40,
            "master_setup_ap_password": "Master_Setup-AP_0123456789",
            "backup_setup_ap_password": "Backup_Setup-AP_0123456789",
        }

        def validate(payload):
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                return subprocess.run(
                    [sys.executable, str(validator), handle.name],
                    capture_output=True,
                    text=True,
                    check=False,
                )

        self.assertEqual(validate(valid).returncode, 0)
        for invalid in (
            {key: value for key, value in valid.items()
             if key != "master_setup_ap_password"},
            {**valid, "backup_setup_ap_password": 12345},
            {**valid, "master_setup_ap_password": "short"},
            {**valid, "master_setup_ap_password": "bad password with spaces"},
            {**valid, "master_device_token": 12345},
            {**valid, "ok": False},
            [],
        ):
            result = validate(invalid)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Master_Setup", result.stderr)
            self.assertNotIn("Backup_Setup", result.stderr)

    def test_build_script_invokes_fail_closed_credential_validator(self):
        script = (ROOT / "scripts/ci-compile-firmware.sh").read_text(encoding="utf-8")
        self.assertIn("scripts/validate-jarvis-firmware-credentials.py", script)
        self.assertNotIn("len(data[key])", script)


if __name__ == "__main__":
    unittest.main()
