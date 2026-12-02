# SAFE-ELEC security remediation gates

This branch does not deploy to Production and does not issue relay commands.

## Required Render environment before a future Production deployment

- `SECRET_KEY`: generate a unique random value (at least 32 bytes); never commit it.
- `USER_PASSWORD_HASHES_JSON`: JSON object keyed by the existing usernames (`admin`, `cust0891`, `cust0002`, `cust0004`). Each value must use `pbkdf2_sha256$600000$<salt-hex>$<digest-hex>`.
- `CORS_ALLOWED_ORIGINS`: exact trusted browser origins only. Leave unset for same-origin use; the server then emits no CORS allow-origin policy.
- Keep `DEVICE_TOKENS_JSON`, Supabase credentials, and JARVIS integration credentials in Render secret environment only. Never commit or log their values.

Generate a Flask secret locally:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Generate password hashes locally without echoing passwords:

```python
import getpass, hashlib, json, secrets
users = {}
for username in ("admin", "cust0891", "cust0002", "cust0004"):
    password = getpass.getpass(f"New password for {username}: ")
    salt = secrets.token_hex(16)
    iterations = 600000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
    users[username] = f"pbkdf2_sha256${iterations}${salt}${digest}"
print(json.dumps(users))
```

Set the generated JSON as `USER_PASSWORD_HASHES_JSON` in Render. Production startup intentionally fails closed until both `SECRET_KEY` and `USER_PASSWORD_HASHES_JSON` are configured. This is a credential migration gate; do not reuse the legacy shared test password.

## Firmware compatibility gate

The repository currently contains only `firmware/README.md`, not ESP32 source. Render logs show ESP32 clients polling legacy `GET /api/command`; source comments confirm those legacy GET requests do not send `X-Device-Token`. Do not remove that compatibility path or require a token there until the actual MASTER and BACKUP firmware source is reviewed and updated in a separately approved hardware rollout.

The legacy `GET /api/command` and `GET /api/config` endpoints therefore remain unresolved exposures in this branch. The token-protected `GET /api/device/command` endpoint exists, but live devices have not been migrated to it.

## Validation boundaries

Automated tests may exercise the Flask test client and in-memory relay-state dictionary only. They must not call a physical relay, flash firmware, run OTA, mutate Supabase Production data, or deploy Render.
