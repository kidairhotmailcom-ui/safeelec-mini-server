#pragma once
// Reference only. Never put real device or customer credentials in this file.
// Router Wi-Fi credentials are NOT compile-time macros: provision each physical
// device through its SAFE-ELEC Setup AP. The firmware stores SSID/password in
// that device's NVS, so customer router credentials never enter Git or binaries.
// Trusted Buildkite builds inject the device token, web credentials, and Setup AP
// password from JARVIS Vault into a temporary secrets.h and delete it after build.
#define SAFE_ELEC_DEVICE_TOKEN "REPLACE_WITH_JARVIS_VAULT_CREDENTIAL"
#define SAFE_ELEC_SETUP_AP_PASSWORD "REPLACE_WITH_JARVIS_VAULT_SETUP_AP_PASSWORD"
#define SAFE_ELEC_LINE_TOKEN ""
#define SAFE_ELEC_WEB_USER "REPLACE_WITH_JARVIS_VAULT_WEB_USER"
#define SAFE_ELEC_WEB_PASS "REPLACE_WITH_JARVIS_VAULT_WEB_PASSWORD"
