#pragma once
// Compile-only reference. Never put real customer credentials in this file.
// Copy to secrets.h locally and fill the router SSID/password for this device.
// Keep secrets.h out of Git; Buildkite injects protected values for CI builds.
#define SAFE_ELEC_DEVICE_TOKEN "REPLACE_WITH_JARVIS_VAULT_CREDENTIAL"
#define SAFE_ELEC_WIFI_SSID "REPLACE_WITH_ROUTER_WIFI_SSID"
#define SAFE_ELEC_WIFI_PASS "REPLACE_WITH_ROUTER_WIFI_PASSWORD"
#define SAFE_ELEC_LINE_TOKEN ""
#define SAFE_ELEC_WEB_USER "jarvis-device"
#define SAFE_ELEC_WEB_PASS "CHANGE_ME_NOW"
