#!/usr/bin/env python3
"""Fail-closed validation for JARVIS-issued production firmware credentials."""
import json
import pathlib
import re
import sys


REQUIRED_FIELDS = (
    "master_device_token",
    "backup_device_token",
    "master_web_user",
    "master_web_password",
    "backup_web_user",
    "backup_web_password",
    "master_setup_ap_password",
    "backup_setup_ap_password",
)
STRONG_FIELDS = (
    "master_device_token",
    "backup_device_token",
    "master_web_password",
    "backup_web_password",
)
SETUP_FIELDS = ("master_setup_ap_password", "backup_setup_ap_password")


def reject(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


def main():
    if len(sys.argv) != 2:
        reject("Credential validation requires one JSON file path.")
    try:
        data = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        reject("JARVIS Vault credential response is unreadable or invalid JSON.")
    if not isinstance(data, dict):
        reject("JARVIS Vault credential response must be a JSON object.")
    if data.get("ok") is not True:
        reject("JARVIS did not approve credential delivery.")
    if data.get("credential_authority") != "jarvis_vault":
        reject("Device credential authority mismatch.")
    if data.get("web_credential_authority") != "jarvis_vault":
        reject("Web credential authority mismatch.")

    missing = [key for key in REQUIRED_FIELDS if key not in data]
    if missing:
        reject("JARVIS Vault response is missing required credential fields.")

    for key in REQUIRED_FIELDS:
        value = data[key]
        if (not isinstance(value, str) or not value
                or value.startswith("REPLACE_WITH_")):
            reject("JARVIS Vault response contains an invalid credential field.")

    for key in STRONG_FIELDS:
        if len(data[key]) < 32:
            reject("JARVIS Vault returned a credential below the required strength.")

    # Setup AP secrets are generated as URL-safe random strings; enforce the
    # alphabet before they are embedded in the firmware build.
    for key in SETUP_FIELDS:
        if len(data[key]) < 24 or re.fullmatch(r"[A-Za-z0-9_-]+", data[key]) is None:
            reject("JARVIS Vault returned an invalid or weak Setup AP credential.")


if __name__ == "__main__":
    main()
