from flask import Flask, request, jsonify, render_template_string, session, redirect, url_for, send_file, Response
from flask_cors import CORS
from datetime import datetime, timedelta
import requests
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import xlsxwriter
import io
import os
import json  
import hmac
import hashlib
import time
import math
import unicodedata
from urllib.parse import quote, urlsplit
from functools import wraps

# ==============================
# SAFE-ELEC DEVICE AUTHENTICATION
# ==============================

DEVICE_TOKENS = json.loads(
    os.environ.get("DEVICE_TOKENS_JSON", "{}")
)

# Dedicated read-only integration credential for PETCHNAKA JARVIS CORE.
# Keep this separate from ESP32 DEVICE_TOKENS_JSON.
JARVIS_INTEGRATION_TOKEN = os.environ.get("JARVIS_INTEGRATION_TOKEN", "").strip()
JARVIS_CORE_API_URL = os.environ.get("JARVIS_CORE_API_URL", "https://petchnikka-jarvis-core.onrender.com").strip().rstrip("/")

# SAFE-ELEC owns its project, device registry, credentials and telemetry.
# IoT Core is optional and linked only through an explicit mapping table.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SAFE_ELEC_PROJECT_KEY = os.environ.get("SAFE_ELEC_PROJECT_KEY", "safe-elec-v4-2")
_safe_elec_project_cache = {"id": None, "checked_at": 0}
_safe_elec_registry_last_sync = 0
_safe_elec_registry_available = False
_safe_elec_registry_last_error = "NOT_SYNCED"

def _db_headers():
    return {"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}", "Content-Type": "application/json"}

def _db_enabled():
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)

def _safe_elec_project_id():
    if not _db_enabled(): return None
    if time.time() - _safe_elec_project_cache["checked_at"] < 30: return _safe_elec_project_cache["id"]
    try:
        res=requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_projects",headers=_db_headers(),
          params={"project_key":f"eq.{SAFE_ELEC_PROJECT_KEY}","status":"eq.active","select":"id","limit":"1"},timeout=8)
        res.raise_for_status(); rows=res.json(); project_id=rows[0]["id"] if rows else None
        _safe_elec_project_cache.update({"id":project_id,"checked_at":time.time()}); return project_id
    except Exception as exc:
        _safe_elec_project_cache.update({"id":None,"checked_at":time.time()})
        print(f"[SAFE_ELEC] project lookup failed: {type(exc).__name__}"); return None

def _safe_elec_valid_device_id(device_id):
    return (isinstance(device_id, str) and 1 <= len(device_id) <= 128
            and all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in device_id))


def _safe_elec_device_record(device_key):
    if not _safe_elec_valid_device_id(device_key):
        return None
    project_id = _safe_elec_project_id()
    if not _db_enabled() or not project_id:
        return None
    try:
        registry = requests.get(
            f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
            headers=_db_headers(),
            params={"device_id": f"eq.{device_key}", "project_id": f"eq.{project_id}",
                    "select": "device_id,project_id,installation_status,device_name,customer_id,site_name",
                    "limit": "1"},
            timeout=8,
        )
        registry.raise_for_status()
        registry_rows = registry.json()
        if not isinstance(registry_rows, list) or not registry_rows:
            return None
        registry_record = registry_rows[0]
        if registry_record.get("installation_status") == "retired":
            return None
        credential_response = requests.get(
            f"{SUPABASE_URL}/rest/v1/safe_elec_device_credentials",
            headers=_db_headers(),
            params={"device_id": f"eq.{device_key}", "is_active": "eq.true",
                    "select": "device_id,token_hash,is_active", "limit": "1"},
            timeout=8,
        )
        credential_response.raise_for_status()
        credential_rows = credential_response.json()
        if not isinstance(credential_rows, list) or not credential_rows:
            return None
        # Preserve registry state and attach only the active credential fields.
        return {**registry_record, **credential_rows[0]}
    except (requests.RequestException, ValueError, TypeError, IndexError) as exc:
        print(f"[SAFE-ELEC] credential lookup failed: {type(exc).__name__}")
        return None

def _safe_elec_token_valid(device_key, token):
    record=_safe_elec_device_record(device_key)
    if not record or not record.get("token_hash"): return False
    digest=hashlib.sha256(token.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest,record["token_hash"])

def _safe_elec_fetch_registry_rows(project_id):
    """Read all native registry pages; detect server-side row caps without truncating."""
    rows, offset, page_size = [], 0, 1000
    while True:
        response = requests.get(
            f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
            headers={**_db_headers(), "Prefer": "count=exact"},
            params={"project_id": f"eq.{project_id}",
                    "select": "device_id,device_name,installation_status,customer_id,site_name,province,site_type,is_online,last_seen,last_payload,created_at",
                    "order": "created_at.asc,device_id.asc",
                    "limit": str(page_size), "offset": str(offset)}, timeout=20)
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise ValueError("SAFE_ELEC_REGISTRY_INVALID_RESPONSE")
        rows.extend(batch)
        total = None
        content_range = response.headers.get("Content-Range", "") if hasattr(response, "headers") else ""
        if "/" in content_range:
            try:
                total = int(content_range.rsplit("/", 1)[1])
            except ValueError:
                total = None
        if total is not None:
            if offset + len(batch) >= total:
                break
            if not batch:
                raise RuntimeError("SAFE_ELEC_REGISTRY_PAGINATION_STALLED")
            offset += len(batch)
        else:
            if len(batch) < page_size:
                break
            offset += len(batch)
    return rows


def sync_safe_elec_device_registry():
    """Atomically reconcile in-memory devices with the complete native registry."""
    global _safe_elec_registry_last_sync, _safe_elec_registry_available, _safe_elec_registry_last_error
    if not _db_enabled():
        _safe_elec_registry_available = False
        _safe_elec_registry_last_error = "DATABASE_NOT_CONFIGURED"
        return
    if time.time() - _safe_elec_registry_last_sync < 30:
        return
    project_id = _safe_elec_project_id()
    if not project_id:
        _safe_elec_registry_available = False
        _safe_elec_registry_last_error = "PROJECT_UNAVAILABLE"
        _safe_elec_registry_last_sync = time.time()
        print("[SAFE-ELEC] registry sync blocked: project unavailable")
        return
    try:
        rows = _safe_elec_fetch_registry_rows(project_id)
        fresh_devices, status_updates = [], []
        now = datetime.now().astimezone()
        for row in rows:
            key = row.get("device_id")
            if not isinstance(key, str) or not key:
                continue
            dev = copy.deepcopy(TEMPLATE)
            dev.update({"device_id": key, "project_id": project_id,
                        "device_name": row.get("device_name") or key,
                        "installation_status": row.get("installation_status") or "awaiting_installation",
                        "customer_id": row.get("customer_id") or "",
                        "site_name": row.get("site_name") or key,
                        "province": row.get("province") or "",
                        "site_type": row.get("site_type") or ""})
            dev["role"] = "MASTER" if dev["site_type"] == "main" else "BACKUP" if dev["site_type"] == "backup" else "STANDALONE"
            payload = _safe_elec_normalize_telemetry_payload(row.get("last_payload") or {})
            for field, value in payload.items():
                if field in dev and field not in ("sensors", "fault_list"):
                    dev[field] = value
            parsed = None
            if row.get("last_seen"):
                try:
                    parsed = datetime.fromisoformat(str(row["last_seen"]).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.astimezone()
                    dev["last_seen"] = parsed.astimezone().replace(tzinfo=None)
                    dev["last_updated"] = parsed.astimezone().strftime("%H:%M:%S")
                except (TypeError, ValueError):
                    dev["last_seen"] = None
                    parsed = None
            installation = dev["installation_status"]
            if installation == "retired":
                dev["is_online"], dev["status_summary"] = False, "retired"
            elif installation == "awaiting_installation":
                dev["is_online"], dev["status_summary"] = False, "awaiting_installation"
            elif installation == "installed" and parsed is not None:
                age = (now - parsed.astimezone()).total_seconds()
                dev["is_online"] = 0 <= age < CONFIG["STANDARD"]["OFFLINE_SEC"]
                dev["status_summary"] = "online" if dev["is_online"] else "offline"
            else:
                dev["is_online"] = False
                dev["status_summary"] = "offline" if installation == "installed" else "unknown"
            if bool(row.get("is_online")) != bool(dev["is_online"]):
                status_updates.append((key, bool(dev["is_online"])))
            fresh_devices.append(dev)
        # Publish only after every page succeeds; stale rows cannot linger.
        devices[:] = fresh_devices
        _safe_elec_registry_last_sync = time.time()
        _safe_elec_registry_available = True
        _safe_elec_registry_last_error = None
        for key, online in status_updates:
            try:
                update = requests.patch(
                    f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
                    headers={**_db_headers(), "Prefer": "return=minimal"},
                    params={"device_id": f"eq.{key}", "project_id": f"eq.{project_id}"},
                    json={"is_online": online, "updated_at": datetime.now().astimezone().isoformat()},
                    timeout=5)
                update.raise_for_status()
            except requests.RequestException as exc:
                print(f"[SAFE-ELEC] status persistence failed for {key}: {type(exc).__name__}")
        print(f"[SAFE-ELEC] native registry reconciled: {len(rows)} device(s)")
    except Exception as exc:
        _safe_elec_registry_available = False
        _safe_elec_registry_last_error = type(exc).__name__
        _safe_elec_registry_last_sync = time.time()
        print(f"[SAFE-ELEC] registry sync failed: {type(exc).__name__}")

def persist_safe_elec_telemetry(device_key, payload, observed_at):
    if not _db_enabled():
        return None
    project_id = _safe_elec_project_id()
    safe_payload = _safe_elec_normalize_telemetry_payload(payload)
    if not project_id or not _safe_elec_device_record(device_key):
        print(f"[SAFE-ELEC] telemetry rejected: device credential not registered ({device_key})")
        return False
    timestamp = observed_at.astimezone().isoformat()
    try:
        response = requests.post(
            f"{SUPABASE_URL}/rest/v1/safe_elec_telemetry",
            headers={**_db_headers(), "Prefer": "return=minimal"},
            json={"project_id": project_id, "device_id": device_key, "observed_at": timestamp,
                  "payload": safe_payload, "quality": {"transport": "https", "auth": "device_token"}},
            timeout=8)
        response.raise_for_status()
        response = requests.patch(
            f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
            headers={**_db_headers(), "Prefer": "return=minimal"},
            params={"device_id": f"eq.{device_key}", "project_id": f"eq.{project_id}"},
            json={"is_online": True, "installation_status": "installed", "last_seen": timestamp,
                  "last_payload": safe_payload, "updated_at": timestamp}, timeout=8)
        response.raise_for_status()
        return True
    except Exception as exc:
        print(f"[SAFE-ELEC] telemetry persistence failed: {type(exc).__name__}")
        return False

def _latest_safe_elec_telemetry(device_key):
    """Read the authoritative latest received telemetry, independent of web worker memory."""
    if not _db_enabled():
        return None
    project_id = _safe_elec_project_id()
    if not project_id:
        raise requests.RequestException("SAFE_ELEC_PROJECT_UNAVAILABLE")
    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/safe_elec_telemetry",
        headers=_db_headers(),
        params={
            "project_id": f"eq.{project_id}",
            "device_id": f"eq.{device_key}",
            "select": "received_at,observed_at,payload",
            "order": "received_at.desc",
            "limit": "1",
        },
        timeout=8,
    )
    response.raise_for_status()
    rows = response.json()
    return rows[0] if rows else None


def _clear_dashboard_sensor_values(device, label="ไม่มีข้อมูล"):
    """Never expose cached sensor readings when telemetry is not current."""
    sensors = device.get("sensors") or {}
    for sensor_key in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
        sensor = sensors.get(sensor_key)
        if isinstance(sensor, dict):
            sensor["value"] = label
            sensor["ok"] = None


def _clear_dashboard_measurements(device):
    """Remove stale measurement values from response copies without changing registry metadata."""
    for field in SAFE_ELEC_NUMERIC_FIELDS:
        device[field] = None
    for field in SAFE_ELEC_BOOLEAN_FIELDS:
        device[field] = None
    for field in ("power_status", "ip_address", "firmware_version", "connection_type"):
        device[field] = None
    device["fault_list"] = []
    device["alert_level"] = "normal"
    _clear_dashboard_sensor_values(device, "ไม่มีข้อมูลปัจจุบัน")


def _apply_dashboard_telemetry(device, row):
    """Overlay one database snapshot onto a response copy; never mutate process-global state."""
    if device.get("installation_status") in ("retired", "awaiting_installation"):
        status = device.get("installation_status")
        device["telemetry_status"] = status
        device["telemetry_received_at"] = None
        device["telemetry_age_seconds"] = None
        device["telemetry_stale"] = True
        device["is_online"] = False
        device["status_summary"] = status
        _clear_dashboard_measurements(device)
        return
    if not row:
        device["telemetry_status"] = "no_data"
        device["telemetry_received_at"] = None
        device["telemetry_age_seconds"] = None
        device["telemetry_stale"] = True
        device["is_online"] = False
        device["status_summary"] = "offline"
        _clear_dashboard_measurements(device)
        return
    payload = _safe_elec_normalize_telemetry_payload(row.get("payload"))
    if not payload:
        _clear_dashboard_measurements(device)
    for normalized_key, value in payload.items():
        if normalized_key in device and normalized_key not in ("sensors", "fault_list"):
            device[normalized_key] = value
    for sensor_key in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
        if sensor_key not in payload:
            device["sensors"][sensor_key]["value"] = "รอข้อมูล"
            device["sensors"][sensor_key]["ok"] = None
            continue
        value = payload[sensor_key]
        if isinstance(value, bool) or isinstance(value, (int, float)):
            device["sensors"][sensor_key]["value"] = value
        elif value is None or value == "":
            device["sensors"][sensor_key]["value"] = "รอข้อมูล"
        else:
            # Keep firmware-formatted values (for example, "28.9 °C") intact.
            try:
                device["sensors"][sensor_key]["value"] = float(str(value).strip())
            except (TypeError, ValueError):
                device["sensors"][sensor_key]["value"] = value

    received_at = row.get("received_at")
    device["telemetry_received_at"] = received_at
    try:
        received_dt = datetime.fromisoformat(str(received_at).replace("Z", "+00:00"))
        if received_dt.tzinfo is None:
            received_dt = received_dt.astimezone()
        age = (datetime.now().astimezone() - received_dt.astimezone()).total_seconds()
        if age < 0:
            device["telemetry_age_seconds"] = None
            device["telemetry_stale"] = True
            device["telemetry_status"] = "invalid_timestamp"
            device["is_online"] = False
            device["status_summary"] = "offline"
            _clear_dashboard_measurements(device)
            return
        device["telemetry_age_seconds"] = round(age, 1)
        device["telemetry_stale"] = age >= CONFIG["STANDARD"]["OFFLINE_SEC"]
        device["telemetry_status"] = "stale" if device["telemetry_stale"] else "live"
        device["last_seen"] = received_dt
        device["last_updated"] = received_dt.astimezone().strftime("%H:%M:%S")
        device["is_online"] = not device["telemetry_stale"]
        if device["telemetry_stale"]:
            device["status_summary"] = "offline"
            # The last database row is historical once it exceeds OFFLINE_SEC.
            # Do not display its numeric sensor values as if they were current.
            _clear_dashboard_measurements(device)
    except (TypeError, ValueError):
        device["telemetry_age_seconds"] = None
        device["telemetry_stale"] = True
        device["telemetry_status"] = "unavailable"
        device["is_online"] = False
        _clear_dashboard_measurements(device)


def device_api_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):

        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}

        device_id = (
            request.args.get("device_id")
            or data.get("device_id")
        )

        token = request.headers.get("X-Device-Token", "")
        if not _safe_elec_valid_device_id(device_id.strip() if isinstance(device_id, str) else None) or not token:
            return jsonify({"ok": False, "error": "UNKNOWN_DEVICE"}), 401
        device_id = device_id.strip()
        expected = DEVICE_TOKENS.get(device_id)

        env_token_valid = bool(expected and hmac.compare_digest(token, expected))
        db_token_valid = False if env_token_valid else _safe_elec_token_valid(device_id, token)
        if not (env_token_valid or db_token_valid):
            return jsonify({"ok": False, "error": "INVALID_DEVICE_TOKEN"}), 401

        return fn(*args, **kwargs)

    return wrapper

def _safe_elec_owner_session_required():
    if not session.get("username"):
        return jsonify({"ok": False, "error": "OWNER_AUTHENTICATION_REQUIRED"}), 401
    if session.get("cust_id") != "ALL":
        return jsonify({"ok": False, "error": "ADMIN_REQUIRED"}), 403
    return None


app = Flask(__name__)
def _safe_elec_configured_secret(value):
    secret = value.strip() if isinstance(value, str) else ""
    return secret if len(secret) >= 32 else ""


def _safe_elec_valid_origin(value):
    if not isinstance(value, str) or not value or value == "null" or "*" in value:
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            return False
        if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return False
        if parsed.scheme == "http" and parsed.hostname.lower() not in ("localhost", "127.0.0.1", "::1"):
            return False
        return True
    except ValueError:
        return False


# Never ship a predictable Flask signing key. A configured key must be at least 32 chars.
app = Flask(__name__)
app.secret_key = _safe_elec_configured_secret(os.environ.get("SECRET_KEY", "")) or os.urandom(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "true").strip().lower() in ("1", "true", "yes"),
)
_safe_elec_allowed_origins = [
    origin.strip().rstrip("/") for origin in os.environ.get("SAFE_ELEC_ALLOWED_ORIGINS", "").split(",")
    if _safe_elec_valid_origin(origin.strip())
]
CORS(app, origins=_safe_elec_allowed_origins, supports_credentials=True)


def _safe_elec_configured_password(variable_name):
    password = os.environ.get(variable_name, "")
    return password if isinstance(password, str) and len(password) >= 12 else ""


# Credentials are supplied only through Render environment variables.
# Empty/missing values disable that account; no shared default password exists.
USER_DB = {
    "admin": {"password": _safe_elec_configured_password("SAFE_ELEC_ADMIN_PASSWORD"), "name": "ผู้ดูแลระบบ", "customer_id": "ALL"},
    "cust0891": {"password": _safe_elec_configured_password("SAFE_ELEC_CUST0891_PASSWORD"), "name": "อาคารหลัก ขอนแก่น", "customer_id": "CUST-0891"},
    "cust0002": {"password": _safe_elec_configured_password("SAFE_ELEC_CUST0002_PASSWORD"), "name": "สาขาเชียงใหม่", "customer_id": "CUST-0002"},
    "cust0004": {"password": _safe_elec_configured_password("SAFE_ELEC_CUST0004_PASSWORD"), "name": "โรงงานผลิต ระยอง", "customer_id": "CUST-0004"},
}

# Per-process login throttling; never trust forwarded IP headers from clients.
_LOGIN_FAILURES = {}
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_FAILURES = 5


CONFIG = {
    "SYSTEM_NAME": "SAFE-ELEC Smart Energy System",
    "VERSION": "3.0.0-FULL-DEPLOY",
    "STANDARD": {
        "V3_NOM": 380, "V3_MIN": 342, "V3_MAX": 418,
        "V1_NOM": 220, "V1_MIN": 198, "V1_MAX": 242,
        "TEMP_MIN": -10, "TEMP_MAX": 75, "TEMP_ALERT": 60,
        "HUMI_MIN": 20, "HUMI_MAX": 90,
        "BALANCE_MAX_A": 5.0, "BALANCE_MAX_PCT": 10.0,
        "OFFLINE_SEC": 90,
        "GND_RES_OK": 10.0, "GND_RES_WARN": 30.0,
        "GND_V_OK": 2.0,
        "BACKUP_HEARTBEAT_SEC": 3,
    },
    "SITE_TYPES": {
        "convenience": "ร้านสะดวกซื้อ", "shop": "ร้านค้าทั่วไป",
        "factory": "โรงงาน", "hotel": "โรงแรม", "office": "สำนักงาน",
    },
    "ALERT": {
        "ENABLED": True,
        "LINE_TOKEN": os.environ.get("LINE_TOKEN", ""),
        "EMAIL_TO": os.environ.get("EMAIL_TO", ""),
        "EMAIL_FROM": os.environ.get("EMAIL_FROM", ""),
        "SMTP_SERVER": "smtp.gmail.com",  
        "SMTP_PORT": 587,
        "SMTP_PASS": os.environ.get("SMTP_PASS", ""),
        "SEND_REPEAT_DELAY_MIN": 30,
    },
    "REPORT": {
        "AUTO_SEND": True,
        "SCHEDULE_TIME": "09:00",
        "DAY_OF_MONTH": 1,
    },

   "ENERGY": {
        "ENABLED": True,
        "DAILY_TARGET_KWH": 4.0,
        "ELECTRICITY_RATE": 4.22,
        "PF": 0.9,
        "WARNING_PCT": 105,
        "LOSS_CURRENT_THRESHOLD": 0.2,
    } 
}
FIELD_MAP = {
    "id": "device_id", "esp_id": "device_id", "esp": "device_id",
    "site": "site_name", "cust": "customer_id", "role": "role",
    "is_master": "is_master", "active": "backup_active", "backup_active": "backup_active",
    "partner": "partner_online", "partner_online": "partner_online", "master": "is_master",
    "t": "current_temp", "temp": "current_temp", "temperature": "current_temp", "temp_max_c": "current_temp",
    "humi": "humidity", "rh": "humidity", "humidity_rh": "humidity",
    "v12": "v_l1_l2", "v23": "v_l2_l3", "v31": "v_l3_l1",
    "vl1l2": "v_l1_l2", "vl2l3": "v_l2_l3", "vl3l1": "v_l3_l1",
    "v_ab": "v_l1_l2", "v_bc": "v_l2_l3", "v_ca": "v_l3_l1",
    "i1": "a_l1", "i2": "a_l2", "i3": "a_l3",
    "il1": "a_l1", "il2": "a_l2", "il3": "a_l3",
    "ia": "a_l1", "ib": "a_l2", "ic": "a_l3", "in": "a_n",
    "power": "power_kw", "kw": "power_kw", "p_total": "power_kw", "power_total_kw": "power_kw",
    "vz1": "z1_v", "v_z1": "z1_v", "vzone1": "z1_v", "sub1_v": "z1_v",
    "az1": "z1_a", "a_z1": "z1_a", "azone1": "z1_a", "sub1_a": "z1_a",
    "wz1": "z1_w", "w_z1": "z1_w", "sub1_w": "z1_w",
    "vz2": "z2_v", "v_z2": "z2_v", "vzone2": "z2_v", "sub2_v": "z2_v",
    "az2": "z2_a", "a_z2": "z2_a", "azone2": "z2_a", "sub2_a": "z2_a",
    "wz2": "z2_w", "w_z2": "z2_w", "sub2_w": "z2_w",
    "vz3": "z3_v", "v_z3": "z3_v", "vzone3": "z3_v", "sub3_v": "z3_v",
    "az3": "z3_a", "a_z3": "z3_a", "azone3": "z3_a", "sub3_a": "z3_a",
    "wz3": "z3_w", "w_z3": "z3_w", "sub3_w": "z3_w",
    "gnd_r": "gnd_resistance_ohm", "ground_res": "gnd_resistance_ohm",
    "res_gnd": "gnd_resistance_ohm", "r_gnd": "gnd_resistance_ohm",
    "gnd_ohm": "gnd_resistance_ohm", "ground_resistance_ohm": "gnd_resistance_ohm",
    "gnd_v": "gnd_voltage_v", "ground_v": "gnd_voltage_v",
    "v_leak": "gnd_voltage_v", "v_gnd": "gnd_voltage_v",
    "leak_volt": "gnd_voltage_v", "ground_leak_voltage_v": "gnd_voltage_v",
    "wiring": "wiring_fault", "shutdown": "critical_shutdown",
    "psu_status": "power_status", "relay": "relay_state",
    "relay_state": "relay_state", "lock": "safety_lock",
    "safety_lock": "safety_lock",
    "local_ip": "ip_address", "ip": "ip_address",
    "sens_current": "sens_current",
    "sens_temp": "sens_temp",
    "sens_volt": "sens_volt",
    "sens_heat": "sens_heat",
    "sens_ground": "sens_ground",
}

SAFE_ELEC_TELEMETRY_FIELDS = {
    "current_temp", "humidity", "v_l1_l2", "v_l2_l3", "v_l3_l1",
    "a_l1", "a_l2", "a_l3", "a_n", "power_kw",
    "z1_v", "z1_a", "z1_w", "z2_v", "z2_a", "z2_w", "z3_v", "z3_a", "z3_w",
    "z4_v", "z4_a", "z4_w", "z5_v", "z5_a", "z5_w", "z6_v", "z6_a", "z6_w",
    "z_total_a", "gnd_resistance_ohm", "gnd_voltage_v", "power_status",
    "wiring_fault", "critical_shutdown", "relay_state", "safety_lock",
    "backup_active", "partner_online", "ip_address", "firmware_version", "connection_type",
    "sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground",
}
SAFE_ELEC_NUMERIC_FIELDS = {
    "current_temp", "humidity", "v_l1_l2", "v_l2_l3", "v_l3_l1",
    "a_l1", "a_l2", "a_l3", "a_n", "power_kw",
    "z1_v", "z1_a", "z1_w", "z2_v", "z2_a", "z2_w", "z3_v", "z3_a", "z3_w",
    "z4_v", "z4_a", "z4_w", "z5_v", "z5_a", "z5_w", "z6_v", "z6_a", "z6_w",
    "z_total_a", "gnd_resistance_ohm", "gnd_voltage_v",
}
SAFE_ELEC_BOOLEAN_FIELDS = {"wiring_fault", "critical_shutdown", "relay_state", "safety_lock", "backup_active", "partner_online"}


def _safe_elec_normalize_telemetry_payload(payload):
    """Identity, tenancy, role and installation fields remain server-owned."""
    if not isinstance(payload, dict):
        return {}
    normalized = {}
    for raw_key, value in payload.items():
        key = str(raw_key).lower().strip()
        field = FIELD_MAP.get(key, key)
        if field not in SAFE_ELEC_TELEMETRY_FIELDS:
            continue
        if field in SAFE_ELEC_NUMERIC_FIELDS:
            if isinstance(value, bool):
                continue
            try:
                number = float(value)
                if math.isfinite(number):
                    normalized[field] = number
            except (TypeError, ValueError, OverflowError):
                continue
        elif field in SAFE_ELEC_BOOLEAN_FIELDS:
            if isinstance(value, bool):
                normalized[field] = value
        elif field in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
            if isinstance(value, bool) or isinstance(value, (int, float)):
                if not isinstance(value, float) or math.isfinite(value):
                    normalized[field] = value
            elif isinstance(value, str):
                normalized[field] = value[:128]
        elif isinstance(value, str):
            normalized[field] = value[:256]
    return normalized


DEVICE_LIST = [
    ("SAFE-001", "แผงหลัก+ย่อย อาคารหลัก", "CUST-0891", "ขอนแก่น", "office"),
    ("SAFE-001-BAK", "สำรอง — แผงหลัก อาคารหลัก", "CUST-0891", "ขอนแก่น", "office"),
]

TEMPLATE = {
    "device_id": "", "site_name": "", "customer_id": "",
    "province": "", "site_type": "",
    "last_updated": "-", "last_seen": None,
    "ip_address": "", "firmware_version": "", "connection_type": "",
    "is_online": False, "status_summary": "offline",
    "last_alert_sent": None,
    "role": "UNKNOWN", "is_master": False,
    "backup_active": False, "partner_online": True, "partner_id": "",
    "current_temp": 0.0, "humidity": 0.0, "power_status": "MAIN AC",
    "wiring_fault": False, "critical_shutdown": False,
    "relay_state": True, "safety_lock": False,
    "v_l1_l2": 380.0, "v_l2_l3": 380.0, "v_l3_l1": 380.0,
    "a_l1": 0.0, "a_l2": 0.0, "a_l3": 0.0, "a_n": 0.0,
    "power_kw": 0.0, "balance_3ph_ok": True,
    "z1_v": 220.0, "z1_a": 0.0, "z1_w": 0.0,
    "z2_v": 220.0, "z2_a": 0.0, "z2_w": 0.0,
    "z3_v": 220.0, "z3_a": 0.0, "z3_w": 0.0,
    "z4_v": 220.0, "z4_a": 0.0, "z4_w": 0.0,   # ✅ เพิ่ม
    "z5_v": 220.0, "z5_a": 0.0, "z5_w": 0.0,   # ✅ เพิ่ม
    "z6_v": 220.0, "z6_a": 0.0, "z6_w": 0.0,  
    "z_total_a": 0.0, "z_balance_ok": True,
    "gnd_resistance_ohm": 0.0, "gnd_voltage_v": 0.0, "gnd_system_ok": True,
    "sensors": {
        "temp": {"name": "อุณหภูมิตู้", "value": 0.0, "ok": None},
        "humidity": {"name": "ความชื้น", "value": 0.0, "ok": None},
        "comm": {"name": "สื่อสาร", "value": "ไม่เชื่อมต่อ", "ok": None},
        "psu": {"name": "แหล่งจ่ายภายใน", "value": "ตรวจสอบ", "ok": None},
        "esp": {"name": "อุปกรณ์ ESP", "value": "ไม่เชื่อมต่อ", "ok": None},
        "v_l1_l2": {"name": "แรงดัน L1-L2", "value": 0.0, "ok": None},
        "v_l2_l3": {"name": "แรงดัน L2-L3", "value": 0.0, "ok": None},
        "v_l3_l1": {"name": "แรงดัน L3-L1", "value": 0.0, "ok": None},
        "a_l1": {"name": "กระแสเฟส 1", "value": 0.0, "ok": None},
        "a_l2": {"name": "กระแสเฟส 2", "value": 0.0, "ok": None},
        "a_l3": {"name": "กระแสเฟส 3", "value": 0.0, "ok": None},
        "z1_v": {"name": "โซน1 แรงดัน", "value": 0.0, "ok": None},
        "z1_a": {"name": "โซน1 กระแส", "value": 0.0, "ok": None},
        "z2_v": {"name": "โซน2 แรงดัน", "value": 0.0, "ok": None},
        "z2_a": {"name": "โซน2 กระแส", "value": 0.0, "ok": None},
        "z3_v": {"name": "โซน3 แรงดัน", "value": 0.0, "ok": None},
        "z3_a": {"name": "โซน3 กระแส", "value": 0.0, "ok": None},
        "gnd_resist": {"name": "กราวด์-ความต้านทาน", "value": 0.0, "unit": "Ω", "ok": None},
        "gnd_volt": {"name": "กราวด์-แรงดันรั่ว", "value": 0.0, "unit": "V", "ok": None},
        "dualmode": {"name": "ระบบคู่ขนาน", "value": "รอข้อมูล", "ok": None},
        "sens_current": {"name": "เซ็นเซอร์กระแส", "value": "รอข้อมูล", "ok": None},
        "sens_temp": {"name": "เซ็นเซอร์อุณหภูมิ", "value": "รอข้อมูล", "unit": "°C", "ok": None},
        "sens_volt": {"name": "เซ็นเซอร์แรงดัน", "value": "รอข้อมูล", "ok": None},
        "sens_heat": {"name": "เซ็นเซอร์ความร้อน", "value": "รอข้อมูล", "ok": None},
        "sens_ground": {"name": "เซ็นเซอร์กราวด์", "value": "รอข้อมูล", "ok": None},
    },
    "fault_list": [], "alert_level": "normal",
    "energy_today_kwh": 0.0,
    "energy_yesterday_kwh": 0.0,
    "energy_cost_today": 0.0,
    "energy_target_kwh": 4.0,
    "energy_percent_of_target": 0.0,
    "energy_trend": "-",
    "energy_status": "normal",
    "energy_loss_kwh": 0.0,
    "energy_alerts": [],
    "energy_history": [],
    }

import copy

# สร้างรายการอุปกรณ์โดยเริ่มต้นเป็น OFFLINE จนกว่าจะได้รับข้อมูลจริงจาก ESP32
# deepcopy ป้องกัน sensors ของอุปกรณ์หลายตัวใช้ object ร่วมกัน
# Inventory is loaded exclusively from the authoritative SAFE-ELEC registry.
devices = []

def send_line_alert(message):
    token = CONFIG["ALERT"]["LINE_TOKEN"]
    if not token or not CONFIG["ALERT"]["ENABLED"]:
        print("[LINE] ข้ามส่ง: ยังไม่ได้ตั้งค่า Token หรือปิดใช้งาน")
        return False
    try:
        url = "https://notify-api.line.me/api/notify"
        headers = {"Authorization": f"Bearer {token}"}
        data = {"message": f"\n{message}"}
        res = requests.post(url, headers=headers, data=data, timeout=15)
        if res.status_code == 200:
            print("[LINE] ส่งสำเร็จ ✅")
            return True
        else:
            print(f"[LINE] ส่งไม่สำเร็จ: รหัส {res.status_code} — {res.text}")
            return False
    except Exception as e:
        print(f"[LINE] ผิดพลาด: {type(e).__name__} — {e}")
        return False

def send_email_alert(subject, body, to_email=None, attach_file=None):
    cfg = CONFIG["ALERT"]
    recipient = to_email or cfg["EMAIL_TO"]
    
    print(f"[อีเมล] ถึง: {recipient}")
    print(f"[อีเมล] จาก: {cfg['EMAIL_FROM']}")
    print(f"[อีเมล] เซิร์ฟเวอร์: {cfg['SMTP_SERVER']}:{cfg['SMTP_PORT']}")
    print(f"[อีเมล] SMTP_PASS มีค่า: {'✅ ใช่' if cfg['SMTP_PASS'] else '❌ ไม่มี'}")
    
    if not recipient:
        print("[อีเมล] ❌ ขาด EMAIL_TO")
        return False
    if not cfg["SMTP_PASS"]:
        print("[อีเมล] ❌ ขาด SMTP_PASS")
        return False
    try:
        msg = MIMEMultipart()
        msg["From"] = cfg["EMAIL_FROM"]
        msg["To"] = recipient
        msg["Subject"] = f"SAFE-ELEC: {subject}"
        msg.attach(MIMEText(body, "plain", "utf-8"))
        if attach_file:
            from email.mime.base import MIMEBase
            from email import encoders
            part = MIMEBase('application', 'octet-stream')
            part.set_payload(attach_file["data"])
            encoders.encode_base64(part)
            part.add_header(
                 "Content-Disposition",
                 f"attachment; filename=\"{attach_file['name']}\"",
            )
            msg.attach(part)
        # with smtplib.SMTP(cfg["SMTP_SERVER"], cfg["SMTP_PORT"], timeout=15) as server:
        #    server.set_debuglevel(1)
        #    print("[อีเมล] เริ่ม TLS...")
        #    server.starttls()
        #    print("[อีเมล] กำลังเข้าสู่ระบบ...")
        #    server.login(cfg["EMAIL_FROM"], cfg["SMTP_PASS"])
        #    print("[อีเมล] กำลังส่ง...")
        #    server.send_message(msg)
        print("[อีเมล] ⏭️ ข้ามส่ง — ปิดชั่วคราวบน Render")
        return False
    except Exception as e:
        print(f"[อีเมล] ส่งไม่สำเร็จ: {e}")
        return False

def should_send_alert(dev):
    if not CONFIG["ALERT"]["ENABLED"]:
        return False
    if dev["alert_level"] == "normal":
        return False
    if not dev["last_alert_sent"]:
        return True
    delay = CONFIG["ALERT"]["SEND_REPEAT_DELAY_MIN"] * 60
    elapsed = (datetime.now() - dev["last_alert_sent"]).total_seconds()
    return elapsed > delay

def build_alert_message(dev):
    status_text = {
        "offline": "⚠️ ขาดการติดต่อ",
        "warning": "⚠️ มีสิ่งต้องเฝ้าระวัง",
        "critical": "🔴 ปัญหาร้ายแรง"
    }.get(dev["alert_level"], "แจ้งเตือน")
    backup_note = ""
    if dev.get("backup_active"):
        backup_note = "\n🛡️ ระบบสำรองกำลังทำงานแทน"
    if not dev.get("partner_online", True):
        backup_note = "\n⚠️ ไม่พบคู่ขนาน — ตรวจสอบการเชื่อมต่อ"
    msg = f"""
{'='*35}
📢 {status_text}
📌 อุปกรณ์: {dev['device_id']}
🏢 สถานที่: {dev['site_name']}
📍 ลูกค้า: {dev['customer_id']}
🕐 เวลา: {dev['last_updated']}{backup_note}

รายการปัญหา:
"""
    for f in dev["fault_list"]:
        msg += f"  • {f}\n"
    msg += f"\nดูรายละเอียด: {request.host_url}\n{'='*35}"
    return msg

def trigger_alert(dev):
    if not should_send_alert(dev):
        return
    msg = build_alert_message(dev)
    line_ok = send_line_alert(msg)
    status_text = {
        "offline": "ขาดการติดต่อ",
        "warning": "เฝ้าระวัง",
        "critical": "แจ้งเตือนรุนแรง"
    }.get(dev["alert_level"], "แจ้งเตือน")
    email_ok = send_email_alert(f"{dev['device_id']} — {status_text}", msg)
    if line_ok or email_ok:
        dev["last_alert_sent"] = datetime.now()
        print(f"✅ ส่งแจ้งเตือนสำเร็จ: {dev['device_id']}")

def generate_excel_report(report_devices=None):
    source_devices = devices if report_devices is None else report_devices
    report_devices = [copy.deepcopy(device) for device in source_devices]
    for device in report_devices:
        if not _safe_elec_registry_available or not device.get("is_online"):
            _clear_dashboard_measurements(device)
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output)
    
    # === รูปแบบ ===
    fmt_header = workbook.add_format({'bold': True, 'bg_color': '#1e40af', 'color': '#ffffff', 'align': 'center', 'valign': 'vcenter', 'text_wrap': True})
    fmt_center = workbook.add_format({'align': 'center', 'valign': 'vcenter'})
    fmt_left = workbook.add_format({'align': 'left', 'valign': 'vcenter', 'text_wrap': True})
    fmt_online = workbook.add_format({'color': '#22c55e', 'bold': True, 'align': 'center'})
    fmt_offline = workbook.add_format({'color': '#ef4444', 'bold': True, 'align': 'center'})
    fmt_normal = workbook.add_format({'align': 'center', 'valign': 'vcenter'})
    fmt_red = workbook.add_format({'bg_color': '#fef2f2', 'font_color': '#dc2626', 'align': 'center'})
    fmt_yellow = workbook.add_format({'bg_color': '#fffbeb', 'font_color': '#d97706', 'align': 'center'})
    fmt_green = workbook.add_format({'bg_color': '#f0fdf4', 'font_color': '#16a34a', 'align': 'center'})

    # ===== แผ่น 1: สรุปภาพรวม =====
    ws1 = workbook.add_worksheet("สรุปภาพรวม")
    headers_summary = [
        "วันที่", "เวลา", "รหัสอุปกรณ์", "สถานที่ติดตั้ง", "ลูกค้า", "จังหวัด",
        "บทบาท", "สถานะเชื่อมต่อ", "สถานะระบบ",
        "อุณหภูมิ (°C)", "ความชื้น (%)",
        "กราวด์ R (Ω)", "กราวด์ V (V)",
        "จำนวนปัญหา", "รายการปัญหา"
    ]
    for col, h in enumerate(headers_summary):
        ws1.write(0, col, h, fmt_header)
        ws1.set_column(col, col, 16)
    
    for row, d in enumerate(report_devices, start=1):
        status_fmt = fmt_green if d["alert_level"]=="normal" else fmt_yellow if d["alert_level"]=="warning" else fmt_red
        online_fmt = fmt_online if d["is_online"] else fmt_offline
        role_label = d.get("role", "-")
        if d.get("backup_active"):
            role_label += " (ทำงานแทน)"
        
        ws1.write(row, 0, datetime.now().strftime("%d/%m/%Y"), fmt_center)
        ws1.write(row, 1, d.get("last_updated", "-"), fmt_center)
        ws1.write(row, 2, d["device_id"], fmt_left)
        ws1.write(row, 3, d["site_name"], fmt_left)
        ws1.write(row, 4, d.get("customer_id", "-"), fmt_center)
        ws1.write(row, 5, d.get("province", "-"), fmt_center)
        ws1.write(row, 6, role_label, fmt_center)
        ws1.write(row, 7, "✅ ออนไลน์" if d["is_online"] else "❌ ออฟไลน์", online_fmt)
        ws1.write(row, 8, d["status_summary"], status_fmt)
        ws1.write(row, 9, d.get("current_temp", "-"), fmt_center)
        ws1.write(row, 10, d.get("humidity", "-"), fmt_center)
        ws1.write(row, 11, d.get("gnd_resistance_ohm", "-"), fmt_center)
        ws1.write(row, 12, d.get("gnd_voltage_v", "-"), fmt_center)
        ws1.write(row, 13, len(d.get("fault_list", [])), fmt_center)
        ws1.write(row, 14, "; ".join(d.get("fault_list", ["-"])), fmt_left)

    # ===== แผ่น 2: ข้อมูลเชิงลึก =====
    ws2 = workbook.add_worksheet("ข้อมูลเชิงลึก")
    headers_detail = [
        "รหัส", "สถานที่", "แรงดัน L1-L2 (V)", "แรงดัน L2-L3 (V)", "แรงดัน L3-L1 (V)",
        "กระแส L1 (A)", "กระแส L2 (A)", "กระแส L3 (A)", "กำลังไฟฟ้า (kW)",
        "โซน1 V", "โซน1 A", "โซน2 V", "โซน2 A", "โซน3 V", "โซน3 A",
        "ระบบ 3 เฟส", "ระบบโซน", "แหล่งจ่าย", "รีเลย์", "ล็อกความปลอดภัย"
    ]
    for col, h in enumerate(headers_detail):
        ws2.write(0, col, h, fmt_header)
        ws2.set_column(col, col, 14)
    
    for row, d in enumerate(report_devices, start=1):
        ws2.write(row, 0, d["device_id"], fmt_left)
        ws2.write(row, 1, d["site_name"], fmt_left)
        ws2.write(row, 2, d.get("v_l1_l2", "-"), fmt_center)
        ws2.write(row, 3, d.get("v_l2_l3", "-"), fmt_center)
        ws2.write(row, 4, d.get("v_l3_l1", "-"), fmt_center)
        ws2.write(row, 5, d.get("a_l1", "-"), fmt_center)
        ws2.write(row, 6, d.get("a_l2", "-"), fmt_center)
        ws2.write(row, 7, d.get("a_l3", "-"), fmt_center)
        ws2.write(row, 8, d.get("power_kw", "-"), fmt_center)
        ws2.write(row, 9, d.get("z1_v", "-"), fmt_center)
        ws2.write(row, 10, d.get("z1_a", "-"), fmt_center)
        ws2.write(row, 11, d.get("z2_v", "-"), fmt_center)
        ws2.write(row, 12, d.get("z2_a", "-"), fmt_center)
        ws2.write(row, 13, d.get("z3_v", "-"), fmt_center)
        ws2.write(row, 14, d.get("z3_a", "-"), fmt_center)
        ws2.write(row, 15, "✅ ปกติ" if d.get("balance_3ph_ok") else "⚠️ ไม่สมดุล", fmt_center)
        ws2.write(row, 16, "✅ ปกติ" if d.get("z_balance_ok") else "⚠️ ไม่สมดุล", fmt_center)
        ws2.write(row, 17, d.get("power_status", "-"), fmt_center)
        ws2.write(row, 18, "ON" if d.get("relay_state") else "OFF", fmt_center)
        ws2.write(row, 19, "ล็อก" if d.get("safety_lock") else "ปกติ", fmt_center)

    # ===== แผ่น 3: สถานะเซ็นเซอร์ =====
    ws3 = workbook.add_worksheet("สถานะเซ็นเซอร์")
    headers_sensor = ["รหัสอุปกรณ์", "ชื่อสถานที่", "เซ็นเซอร์", "ค่าที่วัดได้", "สถานะ"]
    for col, h in enumerate(headers_sensor):
        ws3.write(0, col, h, fmt_header)
        ws3.set_column(col, col, 22)
    
    row_num = 1
    for d in report_devices:
        for key, s in d.get("sensors", {}).items():
            status_text = "✅ ปกติ" if s.get("ok") is True else "❌ ผิดปกติ" if s.get("ok") is False else "⏳ รอข้อมูล"
            status_fmt = fmt_green if s.get("ok") is True else fmt_red if s.get("ok") is False else fmt_yellow
            ws3.write(row_num, 0, d["device_id"], fmt_left)
            ws3.write(row_num, 1, d["site_name"], fmt_left)
            ws3.write(row_num, 2, s.get("name", key), fmt_left)
            ws3.write(row_num, 3, s.get("value", "-"), fmt_center)
            ws3.write(row_num, 4, status_text, status_fmt)
            row_num += 1

    workbook.close()
    output.seek(0)
    return {
        "data": output.read(),
        "name": f"SAFE-ELEC-Report-{datetime.now().strftime('%Y%m%d-%H%M%S')}.xlsx"
    }

def check_ground(dev):
    S = CONFIG["STANDARD"]
    faults = []
    gr = dev["gnd_resistance_ohm"]
    dev["sensors"]["gnd_resist"]["value"] = gr
    if gr <= 0:
        dev["sensors"]["gnd_resist"]["ok"] = None
    elif gr > S["GND_RES_WARN"]:
        dev["sensors"]["gnd_resist"]["ok"] = False
        faults.append(f"🔴 กราวด์ไม่ดี! {gr}Ω (มาตรฐาน ≤ {S['GND_RES_OK']}Ω)")
        dev["gnd_system_ok"] = False
    elif gr > S["GND_RES_OK"]:
        dev["sensors"]["gnd_resist"]["ok"] = False
        faults.append(f"⚠️ กราวด์ควรปรับปรุง: {gr}Ω")
    else:
        dev["sensors"]["gnd_resist"]["ok"] = True
    gv = dev["gnd_voltage_v"]
    dev["sensors"]["gnd_volt"]["value"] = gv
    if gv <= 0:
        dev["sensors"]["gnd_volt"]["ok"] = None
    elif gv > S["GND_V_OK"]:
        dev["sensors"]["gnd_volt"]["ok"] = False
        faults.append(f"🔴 แรงดันรั่วสูง: {gv}V (ปกติ ≤ {S['GND_V_OK']}V)")
        dev["gnd_system_ok"] = False
    else:
        dev["sensors"]["gnd_volt"]["ok"] = True
    return faults

def check_balance(i1, i2, i3):
    total = i1 + i2 + i3
    if total <= 0: return True
    avg = total / 3
    for v in [i1, i2, i3]:
        if abs(v - avg) > CONFIG["STANDARD"]["BALANCE_MAX_A"]: return False
        if avg > 0 and abs(v - avg) / avg * 100 > CONFIG["STANDARD"]["BALANCE_MAX_PCT"]: return False
    return True

def check_dual_backup(dev):
    faults = []
    role = dev.get("role", "UNKNOWN")
    is_active = dev.get("backup_active", False)
    partner_online = dev.get("partner_online", True)
    if role == "MASTER":
        dev["sensors"]["dualmode"]["value"] = "ตัวหลัก"
        dev["sensors"]["dualmode"]["ok"] = partner_online
        if not partner_online:
            faults.append("⚠️ ไม่พบตัวสำรอง — ตรวจสอบการเชื่อมต่อ")
    elif role == "BACKUP":
        if is_active:
            dev["sensors"]["dualmode"]["value"] = "ทำงานแทนหลัก ⚡"
            dev["sensors"]["dualmode"]["ok"] = False
            faults.append("🔴 ตัวหลักขาดการติดต่อ — สำรองรับหน้าที่แล้ว")
        else:
            dev["sensors"]["dualmode"]["value"] = "คอยเฝ้าดู"
            dev["sensors"]["dualmode"]["ok"] = True
    else:
        dev["sensors"]["dualmode"]["value"] = "ไม่ระบุ"
        dev["sensors"]["dualmode"]["ok"] = None
    return faults
def calc_power(voltage, current, pf=0.9):
    return round((voltage * current * pf) / 1000, 3)

def update_device_energy(dev, hours=1):
    E = CONFIG["ENERGY"]
    if not E["ENABLED"] or not dev.get("is_online", False):
        return

    z1_kw = calc_power(dev["z1_v"], dev["z1_a"], E["PF"])
    z2_kw = calc_power(dev["z2_v"], dev["z2_a"], E["PF"])
    z3_kw = calc_power(dev["z3_v"], dev["z3_a"], E["PF"])
    total_kw = round(z1_kw + z2_kw + z3_kw, 3)
    
    added_kwh = round(total_kw * hours, 3)
    dev["energy_today_kwh"] = round(dev["energy_today_kwh"] + added_kwh, 3)
    dev["energy_cost_today"] = round(dev["energy_today_kwh"] * E["ELECTRICITY_RATE"], 2)
    
    tgt = dev["energy_target_kwh"]
    dev["energy_percent_of_target"] = round((dev["energy_today_kwh"] / tgt) * 100, 1) if tgt > 0 else 0
    
    if dev["energy_percent_of_target"] > E["WARNING_PCT"]:
        dev["energy_status"] = "🔴 สูงกว่าเป้าหมาย"
    elif dev["energy_percent_of_target"] < 95:
        dev["energy_status"] = "🟢 ประหยัดดี"
    else:
        dev["energy_status"] = "🟡 ปกติ"
    
    if dev["energy_today_kwh"] > dev["energy_yesterday_kwh"]:
        dev["energy_trend"] = "📈 เพิ่มขึ้น"
    elif dev["energy_today_kwh"] < dev["energy_yesterday_kwh"]:
        dev["energy_trend"] = "📉 ลดลง"
    else:
        dev["energy_trend"] = "➡️ คงที่"
    
    dev["energy_alerts"] = []
    for name, v, a in [
        ("โซน1", dev["z1_v"], dev["z1_a"]),
        ("โซน2", dev["z2_v"], dev["z2_a"]),
        ("โซน3", dev["z3_v"], dev["z3_a"])
    ]:
        if 0 < a < E["LOSS_CURRENT_THRESHOLD"] * 5:
            loss_kwh = round(calc_power(v, a) * 24, 2)
            if loss_kwh > 0.01:
                dev["energy_alerts"].append(f"⚠️ {name}: พบกระแสรั่ว สูญเสีย ~{loss_kwh} kWh/วัน")

def check_all(dev):
    # Retired, not-yet-installed, or unverified inventory must not generate
    # ordinary offline alarms or expose cached sensor readings as current.
    installation = dev.get("installation_status")
    if installation in ("retired", "awaiting_installation") or dev.get("status_summary") == "unavailable":
        dev["is_online"] = False
        dev["status_summary"] = installation if installation in ("retired", "awaiting_installation") else "unavailable"
        dev["alert_level"] = "normal"
        dev["fault_list"] = []
        _clear_dashboard_sensor_values(dev, "ไม่มีข้อมูลปัจจุบัน")
        return dev
    S = CONFIG["STANDARD"]
    faults = check_ground(dev)
    faults += check_dual_backup(dev)
    update_device_energy(dev)  
    sensors_list = [
        ("sens_current", "เซ็นเซอร์กระแส"),
        ("sens_temp", "เซ็นเซอร์อุณหภูมิ"),
        ("sens_volt", "เซ็นเซอร์แรงดัน"),
        ("sens_heat", "เซ็นเซอร์ความร้อน"),
        ("sens_ground", "เซ็นเซอร์กราวด์"),
    ]
    
    for key, name in sensors_list:
        val = dev["sensors"][key]["value"]
        # Keep real numeric telemetry visible; do not replace it with "รอข้อมูล".
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            dev["sensors"][key]["ok"] = True
        elif val == "ปกติ" or val is True:
            dev["sensors"][key]["ok"] = True
            dev["sensors"][key]["value"] = "ปกติ"
        elif val in ["เสีย", "ผิดปกติ", False]:
            dev["sensors"][key]["ok"] = False
            dev["sensors"][key]["value"] = "เสีย"
            faults.append(f"❌ {name} ทำงานผิดปกติ")
        elif val not in (None, "", "รอข้อมูล"):
            dev["sensors"][key]["ok"] = None
        else:
            dev["sensors"][key]["ok"] = None
            dev["sensors"][key]["value"] = "รอข้อมูล"
    if dev["is_online"]:
        dev["sensors"]["esp"]["value"] = "เชื่อมต่อปกติ"
        dev["sensors"]["esp"]["ok"] = True
        dev["sensors"]["comm"]["value"] = "ปกติ"
        dev["sensors"]["comm"]["ok"] = True
        dev["sensors"]["psu"]["value"] = "ปกติ"
        dev["sensors"]["psu"]["ok"] = True
    else:
        dev["sensors"]["esp"]["value"] = "ไม่เชื่อมต่อ"
        dev["sensors"]["esp"]["ok"] = None
        dev["sensors"]["comm"]["value"] = "ไม่เชื่อมต่อ"
        dev["sensors"]["comm"]["ok"] = None
        dev["sensors"]["psu"]["value"] = "ตรวจสอบ"
        dev["sensors"]["psu"]["ok"] = None
    t = dev["current_temp"]
    dev["sensors"]["temp"]["value"] = t
    if not dev["is_online"]:
        dev["sensors"]["temp"]["ok"] = None
    elif t < S["TEMP_MIN"] or t > S["TEMP_MAX"]:
        dev["sensors"]["temp"]["ok"] = False
        faults.append(f"❌ อุณหภูมิผิดปกติ: {t}°C")
    elif t >= S["TEMP_ALERT"]:
        dev["sensors"]["temp"]["ok"] = False
        faults.append(f"⚠️ อุณหภูมิสูง: {t}°C")
    else:
        dev["sensors"]["temp"]["ok"] = True
    h = dev["humidity"]
    dev["sensors"]["humidity"]["value"] = h
    if not dev["is_online"] or h == 0:
        dev["sensors"]["humidity"]["ok"] = None
    else:
        dev["sensors"]["humidity"]["ok"] = S["HUMI_MIN"] <= h <= S["HUMI_MAX"]
    for k, v in [("v_l1_l2", dev["v_l1_l2"]), ("v_l2_l3", dev["v_l2_l3"]), ("v_l3_l1", dev["v_l3_l1"])]:
        dev["sensors"][k]["value"] = v
        if not dev["is_online"] or v == 0:
            dev["sensors"][k]["ok"] = None
        else:
            dev["sensors"][k]["ok"] = S["V3_MIN"] <= v <= S["V3_MAX"]
    for k, v in [("a_l1", dev["a_l1"]), ("a_l2", dev["a_l2"]), ("a_l3", dev["a_l3"])]:
        dev["sensors"][k]["value"] = v
        dev["sensors"][k]["ok"] = None if not dev["is_online"] or v == 0 else True
    for k, v in [("z1_v", dev["z1_v"]), ("z2_v", dev["z2_v"]), ("z3_v", dev["z3_v"])]:
        dev["sensors"][k]["value"] = v
        if not dev["is_online"] or v == 0:
            dev["sensors"][k]["ok"] = None
        else:
            dev["sensors"][k]["ok"] = S["V1_MIN"] <= v <= S["V1_MAX"]
    for k, v in [("z1_a", dev["z1_a"]), ("z2_a", dev["z2_a"]), ("z3_a", dev["z3_a"])]:
        dev["sensors"][k]["value"] = v
        dev["sensors"][k]["ok"] = None if not dev["is_online"] or v == 0 else True
    dev["balance_3ph_ok"] = check_balance(dev["a_l1"], dev["a_l2"], dev["a_l3"])
    dev["z_total_a"] = round(dev["z1_a"] + dev["z2_a"] + dev["z3_a"], 2)
    dev["z_balance_ok"] = check_balance(dev["z1_a"], dev["z2_a"], dev["z3_a"])
    if dev["is_online"] and not dev["balance_3ph_ok"]:
        faults.append("⚠️ ระบบ 380V ไม่สมดุล")
    if dev["is_online"] and not dev["z_balance_ok"] and dev["z_total_a"] > 0:
        faults.append("⚠️ ระบบ 220V ไม่สมดุล")
    critical = any("🔴" in f for f in faults)
    warning = any("⚠️" in f for f in faults)
    if not dev["is_online"]:
        dev["status_summary"] = "offline"
        dev["alert_level"] = "critical"
    elif critical:
        dev["status_summary"] = "critical"
        dev["alert_level"] = "critical"
    elif warning:
        dev["status_summary"] = "warning"
        dev["alert_level"] = "warning"
    else:
        dev["status_summary"] = "online"
        dev["alert_level"] = "normal"
    dev["fault_list"] = faults
    trigger_alert(dev)
    return dev


@app.before_request
def check_login():

    # Device-token protected APIs bypass browser-session login only so their
    # route decorators can return machine-readable 401/403 responses.
    if request.path == "/api/data" and request.method in ("GET", "POST"):
        return
    if request.path in ("/api/config", "/api/command") and request.method == "GET":
        return
    if request.path == "/api/command/set" and request.method == "POST":
        return
    if request.path.startswith("/api/devices/") and request.path.endswith("/name") and request.method == "POST":
        return
    if request.path.startswith("/api/ota/"):
        return
    if request.path == "/admin/test-email":
        return

    # ESP32 ขอคำสั่งผ่าน endpoint แบบ token-protected รุ่นใหม่
    if request.path == "/api/device/command" and request.method == "GET":
        return

    # JARVIS read-only integration endpoints authenticate with jarvis_api_required,
    # not the browser's Flask session. Keep this allowlist limited to those routes.
    if request.path in (
        "/api/jarvis/v1/health",
        "/api/jarvis/v1/auto-iot/health",
        "/api/jarvis/v1/devices",
    ) and request.method == "GET":
        return

    # Device-token protected OTA bridge routes; authentication is enforced by device_api_required.
    if request.path.startswith("/api/jarvis/v1/firmware/"):
        return

    # เส้นทางที่ไม่ต้อง Login
    if request.path in [
        "/", "/login", "/do_login", "/logout",
        "/api/devices", "/api/report-excel", "/health"
    ]:
        return

    # หน้าอื่นต้อง Login
    if "username" not in session:
        return redirect("/login")


@app.before_request
def update_online():
    sync_safe_elec_device_registry()
    now = datetime.now().astimezone()
    for device in devices:
        if not _safe_elec_registry_available:
            device["is_online"] = False
            check_all(device)
            device["status_summary"] = "unavailable"
            continue
        installation = device.get("installation_status")
        last_seen = device.get("last_seen")
        parsed = None
        if isinstance(last_seen, datetime):
            parsed = last_seen.astimezone()
        elif isinstance(last_seen, str) and last_seen:
            try:
                parsed = datetime.fromisoformat(last_seen.replace("Z", "+00:00")).astimezone()
            except (TypeError, ValueError):
                parsed = None
        if installation in ("retired", "awaiting_installation"):
            device["is_online"] = False
        elif installation == "installed" and parsed is not None:
            age = (now - parsed).total_seconds()
            device["is_online"] = 0 <= age < CONFIG["STANDARD"]["OFFLINE_SEC"]
        else:
            device["is_online"] = False
        check_all(device)
        if installation == "retired":
            device["status_summary"] = "retired"
        elif installation == "awaiting_installation":
            device["status_summary"] = "awaiting_installation"
        else:
            device["status_summary"] = "online" if device["is_online"] else "offline"


# ===== หน้าแรก =====
def jarvis_api_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not JARVIS_INTEGRATION_TOKEN:
            return jsonify({"ok": False, "error": "JARVIS_INTEGRATION_NOT_CONFIGURED"}), 503
        supplied = request.headers.get("X-Jarvis-Integration-Token", "")
        if not supplied:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                supplied = auth[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, JARVIS_INTEGRATION_TOKEN):
            return jsonify({"ok": False, "error": "UNAUTHORIZED"}), 401
        return fn(*args, **kwargs)
    return wrapper


@app.route("/api/jarvis/v1/health", methods=["GET"])
@jarvis_api_required
def jarvis_integration_health():
    project_id = _safe_elec_project_id() if _db_enabled() else None
    device_rows = []
    for dev in devices:
        telemetry_current = (
            _safe_elec_registry_available
            and dev.get("installation_status") == "installed"
            and bool(dev.get("is_online"))
        )
        device_rows.append({
            "device_id": dev.get("device_id"),
            "role": dev.get("role"),
            "is_online": bool(dev.get("is_online")),
            "status": dev.get("status_summary"),
            "installation_status": dev.get("installation_status"),
            "device_name": dev.get("device_name"),
            "alert_level": dev.get("alert_level") if telemetry_current else "normal",
            "last_seen": dev["last_seen"].astimezone().isoformat() if dev.get("last_seen") else None,
            "last_updated": dev.get("last_updated"),
            "backup_active": bool(dev.get("backup_active")) if telemetry_current else None,
            "partner_online": bool(dev.get("partner_online")) if telemetry_current else None,
            "fault_list": list(dev.get("fault_list") or []) if telemetry_current else [],
            "current_temp": dev.get("current_temp") if telemetry_current else None,
            "humidity": dev.get("humidity") if telemetry_current else None,
            "v_l1_l2": dev.get("v_l1_l2") if telemetry_current else None,
            "v_l2_l3": dev.get("v_l2_l3") if telemetry_current else None,
            "v_l3_l1": dev.get("v_l3_l1") if telemetry_current else None,
            "a_l1": dev.get("a_l1") if telemetry_current else None,
            "a_l2": dev.get("a_l2") if telemetry_current else None,
            "a_l3": dev.get("a_l3") if telemetry_current else None,
            "power_kw": dev.get("power_kw") if telemetry_current else None,
            "relay_state": dev.get("relay_state") if telemetry_current else None,
            "safety_lock": dev.get("safety_lock") if telemetry_current else None,
            "firmware_version": dev.get("firmware_version") if telemetry_current else None,
        })
    return jsonify({
        "ok": True,
        "service": "SAFE-ELEC",
        "integration": "JARVIS CONNECTOR V1",
        "read_only": True,
        "server_time": datetime.now().astimezone().isoformat(),
        "safe_elec_db_configured": _db_enabled(),
        "safe_elec_project_connected": bool(project_id),
        "device_registry_available": _safe_elec_registry_available,
        "device_registry_error": _safe_elec_registry_last_error,
        "registered_devices_loaded": len(devices),
        "devices": device_rows,
    }), 200


def _iot_activity_is_live(timestamp, now=None, freshness_seconds=45):
    """Treat a device as live only when telemetry is recent; registry labels alone are insufficient."""
    if not timestamp:
        return False
    try:
        observed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if observed.tzinfo is None:
            observed = observed.astimezone()
        current = now or datetime.now().astimezone()
        if current.tzinfo is None:
            current = current.astimezone()
        age_seconds = (current - observed).total_seconds()
        return 0 <= age_seconds <= freshness_seconds
    except (TypeError, ValueError):
        return False


def _summarize_iot_core_device_pair(device_rows):
    """Validate the registered MASTER/BACKUP relationship while allowing MASTER-only operation."""
    masters = [row for row in device_rows if row.get("role") == "MASTER"]
    backups = [row for row in device_rows if row.get("role") == "BACKUP"]
    master_key = masters[0].get("device_key") if len(masters) == 1 else None
    backup = backups[0] if len(backups) == 1 else {}
    backup_peer = backup.get("partner_device_key")

    if len(masters) != 1 or len(backups) > 1:
        status = "incomplete_or_mismatched"
    elif not backups:
        status = "master_only"
    elif not master_key or not backup.get("device_key") or backup.get("device_key") == master_key or backup_peer != master_key:
        status = "incomplete_or_mismatched"
    else:
        status = "valid"

    return {
        "status": status,
        "master_device_key": master_key,
        "master_connection_status": masters[0].get("hardware_connection_status", "awaiting_hardware") if len(masters) == 1 else "unknown",
        "backup_device_key": backup.get("device_key"),
        "backup_peer_key": backup_peer,
        "backup_registry_status": backup.get("registry_status"),
        "backup_connection_status": backup.get("hardware_connection_status", "awaiting_hardware") if backup else "not_registered",
    }


def _summarize_iot_core_device_pairs(device_rows):
    """Summarize each explicit MASTER/BACKUP peer relationship independently."""
    by_key = {str(row.get("device_key")): row for row in device_rows if row.get("device_key")}
    pairs = []
    visited = set()
    for row in device_rows:
        if row.get("role") != "MASTER":
            continue
        master_key = str(row.get("device_key") or "")
        peer_key = str(row.get("partner_device_key") or "")
        peer = by_key.get(peer_key) if peer_key else None
        ambiguous_peer = False

        # Some existing registries store the relationship only on the BACKUP.
        # Accept that one-way declaration only when it identifies exactly one
        # BACKUP and the site boundary is consistent; never guess across sites.
        if not peer_key:
            candidates = [
                candidate for candidate in device_rows
                if candidate.get("role") == "BACKUP"
                and str(candidate.get("partner_device_key") or "") == master_key
                and not (
                    row.get("site_id") and candidate.get("site_id")
                    and row.get("site_id") != candidate.get("site_id")
                )
            ]
            if len(candidates) == 1:
                peer = candidates[0]
                peer_key = str(peer.get("device_key") or "")
            elif len(candidates) > 1:
                peer = None
                peer_key = ""
                ambiguous_peer = True

        if ambiguous_peer:
            status = "incomplete_or_mismatched"
        elif not peer:
            # A configured peer key with no registered device is still a
            # master-only/pre-hardware state, not a mismatched live pairing.
            status = "master_only"
        elif peer.get("role") != "BACKUP" or (
            str(peer.get("partner_device_key") or "") not in ("", master_key)
        ) or (
            row.get("site_id") and peer.get("site_id")
            and row.get("site_id") != peer.get("site_id")
        ):
            status = "incomplete_or_mismatched"
        else:
            status = "valid"
        visited.add(master_key)
        if peer_key:
            visited.add(peer_key)
        pairs.append({
            "site_id": row.get("site_id"),
            "master_device_key": master_key,
            "master_connection_status": row.get("hardware_connection_status", "unknown"),
            "backup_device_key": peer_key or None,
            "backup_connection_status": peer.get("hardware_connection_status", "unknown") if peer else "not_registered",
            "status": status,
        })
    for row in device_rows:
        key = str(row.get("device_key") or "")
        if row.get("role") == "BACKUP" and key not in visited:
            pairs.append({"site_id": row.get("site_id"), "master_device_key": None, "backup_device_key": key, "backup_connection_status": row.get("hardware_connection_status", "unknown"), "status": "orphan_backup"})
    return pairs

def _summarize_product_bindings(device_rows):
    """Report explicit product associations; duplicates and missing keys fail closed."""
    required_products = ("safe_elec", "auto_iot_pro")
    per_device = {}
    for index, row in enumerate(device_rows):
        raw_key = row.get("device_key")
        device_key = str(raw_key).strip() if raw_key is not None else ""
        key = device_key or f"__missing_device_key_{index}"
        declared = row.get("product_systems")
        declared = declared if isinstance(declared, list) else []
        normalized = {str(item).strip().lower() for item in declared}
        flags = {
            product: bool(device_key) and product in normalized
            for product in required_products
        }
        if key in per_device:
            per_device[key] = {
                product: per_device[key][product] and flags[product]
                for product in required_products
            }
        else:
            per_device[key] = flags
    complete = bool(device_rows) and all(
        all(product_flags.values()) for product_flags in per_device.values()
    )
    return {
        "status": "complete" if complete else "missing_or_unverified",
        "required_products": list(required_products),
        "devices": per_device,
    }

def load_auto_iot_core_snapshot():
    """Read the shared IoT Core project/device registry without SAFE-ELEC field mapping."""
    project_key = os.environ.get("IOT_PROJECT_KEY", "").strip()
    if not _db_enabled() or not project_key:
        return {
            "configured": False, "connected": False,
            "reason": "IOT_CORE_ENVIRONMENT_NOT_CONFIGURED",
            "project_key": None, "project_status": None,
            "devices": [], "device_pair": {"status": "unconfigured"}
        }
    try:
        project_response = requests.get(
            f"{SUPABASE_URL}/rest/v1/iot_core_projects",
            headers=_db_headers(),
            params={"project_key": f"eq.{project_key}", "select": "id,project_key,status", "limit": "1"},
            timeout=8
        )
        project_response.raise_for_status()
        project_rows = project_response.json()
        if not project_rows:
            return {
                "configured": True, "connected": False,
                "reason": "IOT_CORE_PROJECT_NOT_FOUND",
                "project_key": project_key, "project_status": None,
                "devices": [], "device_pair": {"status": "unconfigured"}
            }
        iot_project = project_rows[0]
        if iot_project.get("status") != "active":
            return {
                "configured": True, "connected": False,
                "reason": "IOT_CORE_PROJECT_NOT_ACTIVE",
                "project_key": project_key, "project_status": iot_project.get("status"),
                "devices": [], "device_pair": {"status": "unconfigured"}
            }

        core_devices = []
        page_size = 200
        max_pages = 100
        for page in range(max_pages):
            offset = page * page_size
            devices_response = requests.get(
                f"{SUPABASE_URL}/rest/v1/iot_core_devices",
                headers=_db_headers(),
                params={
                    "project_id": f"eq.{iot_project['id']}",
                    "select": "id,device_key,display_name,device_type,hardware_model,role,status,capabilities,metadata,last_seen_at,firmware_version",
                    "order": "registered_at.asc,id.asc",
                    "limit": str(page_size),
                    "offset": str(offset),
                },
                timeout=12
            )
            devices_response.raise_for_status()
            page_rows = devices_response.json()
            core_devices.extend(page_rows)
            if len(page_rows) < page_size:
                break
        else:
            # Never silently return a truncated fleet as if it were complete.
            raise RuntimeError("IOT_DEVICE_REGISTRY_PAGE_LIMIT_REACHED")

        # last_seen_at is the device registry heartbeat timestamp. Avoid a global
        # newest-500 telemetry query, which can hide quieter devices in large fleets.
        latest_received_by_device = {
            row.get("id"): row.get("last_seen_at")
            for row in core_devices if row.get("id") and row.get("last_seen_at")
        }
        device_rows = []
        for row in core_devices:
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            capabilities = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
            role = str(row.get("role") or "unknown").upper()
            profile_ids = metadata.get("sensor_profile_ids")
            profile_ids = profile_ids if isinstance(profile_ids, dict) else {}
            sensor_profile_references = {
                "safe_elec": bool(profile_ids.get("safe_elec")),
                "auto_iot_pro": bool(profile_ids.get("auto_iot_pro")),
            }
            device_rows.append({
                "device_key": row.get("device_key"),
                "display_name": row.get("display_name"),
                "device_type": row.get("device_type"),
                "hardware_model": row.get("hardware_model"),
                "role": role,
                "registry_status": row.get("status"),
                "firmware_version": row.get("firmware_version"),
                "capabilities": capabilities,
                "partner_device_key": metadata.get("partner_device_key") or capabilities.get("failover_peer"),
                "site_id": metadata.get("site_id") or metadata.get("site_key") or metadata.get("site_name"),
                "site_name": metadata.get("site_name"),
                "last_seen_at": row.get("last_seen_at"),
                "last_telemetry_received_at": latest_received_by_device.get(row.get("id")),
                "hardware_connection_status": "live" if _iot_activity_is_live(latest_received_by_device.get(row.get("id"))) else "awaiting_hardware",
                "sensor_profile_references": sensor_profile_references,
                "sensor_profile_reference_present": any(sensor_profile_references.values()),
                "product_systems": metadata.get("product_systems")
                    if isinstance(metadata.get("product_systems"), list) else [],
            })

        return {
            "configured": True, "connected": True,
            "project_key": project_key,
            "project_status": iot_project.get("status"),
            "devices": device_rows,
            "device_pair": _summarize_iot_core_device_pair(device_rows),
            "device_pairs": _summarize_iot_core_device_pairs(device_rows),
            "product_bindings": _summarize_product_bindings(device_rows),
        }
    except Exception as exc:
        print(f"[AUTO_IOT] read-only Core lookup failed: {type(exc).__name__}")
        return {
            "configured": True, "connected": False,
            "reason": "IOT_CORE_READ_FAILED",
            "project_key": project_key, "project_status": None,
            "devices": [], "device_pair": {"status": "unavailable"}
        }


@app.route("/api/jarvis/v1/devices", methods=["GET"])
@jarvis_api_required
def jarvis_device_fleet():
    """Paginated, project-scoped SAFE-ELEC inventory with truthful per-device status."""
    if not _db_enabled():
        return jsonify({"ok": False, "error": "DEVICE_REGISTRY_UNAVAILABLE"}), 503
    project_id = _safe_elec_project_id()
    if not project_id:
        return jsonify({"ok": False, "error": "SAFE_ELEC_PROJECT_UNAVAILABLE"}), 503
    try:
        page = max(1, min(int(request.args.get("page", "1")), 1000000))
        page_size = max(1, min(int(request.args.get("page_size", "50")), 200))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "INVALID_PAGINATION"}), 400
    def safe_filter(value):
        # Keep Unicode letters/digits (including Thai) while excluding PostgREST filter syntax.
        return "".join(ch for ch in value if ch.isalnum() or unicodedata.category(ch).startswith("M") or ch in " _-")[:100].strip()

    search = safe_filter(str(request.args.get("q", "")))
    site = safe_filter(str(request.args.get("site", "")))
    status_filter = str(request.args.get("status", "")).strip().lower()
    if status_filter not in ("", "online", "offline", "awaiting_installation", "retired"):
        return jsonify({"ok": False, "error": "INVALID_STATUS_FILTER"}), 400
    params = {"project_id": f"eq.{project_id}", "select": "device_id,device_name,installation_status,customer_id,site_name,province,site_type,is_online,last_seen,last_payload,created_at", "order": "created_at.asc,device_id.asc", "limit": str(page_size), "offset": str((page - 1) * page_size)}
    and_filters = []
    if search:
        and_filters.append("or(device_id.ilike.*" + search + "*,device_name.ilike.*" + search + "*)")
    if site:
        params["site_name"] = "ilike.*" + site + "*"
    now = datetime.now().astimezone()
    cutoff = datetime.fromtimestamp(now.timestamp() - CONFIG["STANDARD"]["OFFLINE_SEC"]).astimezone().isoformat()
    now_iso = now.isoformat()
    if status_filter in ("awaiting_installation", "retired"):
        params["installation_status"] = "eq." + status_filter
    elif status_filter == "online":
        params["installation_status"] = "eq.installed"
        and_filters.append("and(last_seen.gte." + cutoff + ",last_seen.lte." + now_iso + ")")
    elif status_filter == "offline":
        params["installation_status"] = "eq.installed"
        and_filters.append("or(last_seen.is.null,last_seen.lt." + cutoff + ",last_seen.gt." + now_iso + ")")
    if and_filters:
        params["and"] = "(" + ",".join(and_filters) + ")"
    try:
        response = requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_devices", headers={**_db_headers(), "Prefer": "count=exact"}, params=params, timeout=12)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("SAFE_ELEC_FLEET_INVALID_RESPONSE")
        content_range = response.headers.get("Content-Range", "")
        total = None
        if "/" in content_range:
            try: total = int(content_range.rsplit("/", 1)[1])
            except ValueError: total = None
        now = datetime.now().astimezone()
        results = []
        for row in rows:
            last_seen = row.get("last_seen")
            age = None
            installation_status = row.get("installation_status") or "awaiting_installation"
            status = installation_status if installation_status in ("awaiting_installation", "retired") else "offline"
            if installation_status == "installed" and last_seen:
                try:
                    seen = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
                    if seen.tzinfo is None: seen = seen.astimezone()
                    age = round((now - seen.astimezone()).total_seconds(), 1)
                    status = "online" if 0 <= age < CONFIG["STANDARD"]["OFFLINE_SEC"] else "offline"
                except (TypeError, ValueError): status = "unknown"
            results.append({"device_id": row.get("device_id"), "device_name": row.get("device_name") or row.get("device_id"), "customer_id": row.get("customer_id"), "site_name": row.get("site_name"), "province": row.get("province"), "device_type": row.get("site_type"), "installation_status": row.get("installation_status"), "status": status, "last_seen": last_seen, "telemetry_age_seconds": age, "firmware_version": (row.get("last_payload") if isinstance(row.get("last_payload"), dict) else {}).get("firmware_version"), "registered_at": row.get("created_at")})
        return jsonify({"ok": True, "project_id": project_id, "project_key": SAFE_ELEC_PROJECT_KEY, "page": page, "page_size": page_size, "total": total, "has_more": (page * page_size < total) if total is not None else (len(rows) == page_size), "filters": {"q": search, "site": site, "status": status_filter}, "devices": results}), 200
    except requests.RequestException as exc:
        print(f"[SAFE_ELEC] fleet inventory read failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "DEVICE_REGISTRY_READ_FAILED"}), 503

@app.route("/api/jarvis/v1/auto-iot/health", methods=["GET"])
@jarvis_api_required
def jarvis_auto_iot_health():
    """Authenticated, read-only view of the shared IoT Core registry."""
    snapshot = load_auto_iot_core_snapshot()
    device_rows = snapshot.get("devices", [])
    return jsonify({
        "ok": True,
        "service": "AUTO IoT PRO",
        "integration": "JARVIS CONNECTOR V1",
        "read_only": True,
        "shared_mini_server": True,
        "shared_mini_server_connected": _db_enabled(),
        "server_time": datetime.now().astimezone().isoformat(),
        "iot_core_configured": snapshot.get("configured", False),
        "iot_project_connected": snapshot.get("connected", False),
        "iot_project_key": snapshot.get("project_key"),
        "iot_project_status": snapshot.get("project_status"),
        "iot_core_connection_error": snapshot.get("reason"),
        "registered_devices_loaded": len(device_rows),
        "device_pair": snapshot.get("device_pair", {"status": "unavailable"}),
        "device_pairs": snapshot.get("device_pairs", []),
        "product_bindings": snapshot.get("product_bindings", {"status": "unavailable"}),
        "sensor_profile_references_present": sum(
            1 for row in device_rows if row.get("sensor_profile_reference_present")
        ),
        "devices": device_rows,
    }), 200


@app.route("/health", methods=["GET"])
def health():
    project_id = _safe_elec_project_id() if _db_enabled() else None
    return jsonify({
        "ok": True,
        "service": "SAFE-ELEC",
        "safe_elec_db_configured": _db_enabled(),
        "safe_elec_project_connected": bool(project_id),
        "device_registry_available": _safe_elec_registry_available,
        "device_registry_error": _safe_elec_registry_last_error,
        "registered_devices_loaded": len(devices),
    }), 200

@app.route("/")
def home():
    if "username" in session:
        return redirect("/dashboard")
    return redirect("/login")

@app.route("/api/config", methods=["GET"])
@device_api_required
def get_device_config():
    dev_id = request.args.get("device_id", "").strip()
    if not _safe_elec_device_record(dev_id):
        return jsonify({"ok": False, "error": "DEVICE_NOT_AUTHORIZED_IN_REGISTRY"}), 403
    d = next((dev for dev in devices if dev["device_id"] == dev_id), None)
    if not d:
        return jsonify({"ok": False, "error": "DEVICE_NOT_FOUND"}), 404
    # รูปแบบตรงกับ syncConfigFromCloud() ใน firmware ปัจจุบัน
    return jsonify({
        "device_id": dev_id,
        "device_name": d.get("site_name", dev_id),
        "customer_type": d.get("site_type", ""),
        "timers": []
    })

@app.route("/api/data", methods=["GET"])
@device_api_required
def get_data():
    dev_id = request.args.get("device_id", "").strip()
    record = _safe_elec_device_record(dev_id)
    if not record or record.get("installation_status") != "installed":
        return jsonify({"ok": False, "error": "DEVICE_NOT_INSTALLED"}), 403
    for d in devices:
        if d["device_id"] == dev_id:
            return jsonify({
                "device_id": d["device_id"],
                "role": d["role"],
                "backup_active": d["backup_active"],
                "partner_online": d["partner_online"],
                "current_temp": d["current_temp"],
                "humidity": d["humidity"],
                "is_online": d["is_online"],
                "relay_state": d["relay_state"],
                "safety_lock": d["safety_lock"]
            })
    return jsonify({"error": "Not found"}), 404

@app.route("/api/data", methods=["POST"])
@device_api_required
def receive():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_TELEMETRY_PAYLOAD"}), 400
    # Bind the target device to the exact identity authenticated by the decorator.
    # Aliases such as "id"/"esp_id" in telemetry must never redirect a valid token
    # from one device to another device's registry row.
    authenticated_device_id = request.args.get("device_id") or data.get("device_id", "")
    if not isinstance(authenticated_device_id, str) or not authenticated_device_id.strip():
        return jsonify({"ok": False, "error": "DEVICE_ID_REQUIRED"}), 400
    dev_id = authenticated_device_id.strip()
    raw = {}
    for key, value in data.items():
        key_low = str(key).lower().strip()
        field = FIELD_MAP.get(key_low, key_low)
        if field == "device_id":
            continue
        raw[field] = value
    if not _safe_elec_device_record(dev_id):
        return jsonify({"ok": False, "error": "DEVICE_NOT_AUTHORIZED_IN_REGISTRY"}), 403
    device = next((item for item in devices if item.get("device_id") == dev_id), None)
    if device is None:
        return jsonify({"ok": False, "error": "DEVICE_REGISTRY_SYNC_PENDING"}), 503
    telemetry = _safe_elec_normalize_telemetry_payload(raw)
    now = datetime.now().astimezone()
    if persist_safe_elec_telemetry(dev_id, telemetry, now) is not True:
        return jsonify({"ok": False, "error": "SAFE_ELEC_PERSISTENCE_FAILED"}), 503
    for key, value in telemetry.items():
        if key in device and key not in ("sensors", "fault_list"):
            device[key] = value
    for sensor_key in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
        if sensor_key in telemetry:
            device["sensors"][sensor_key]["value"] = telemetry[sensor_key]
    device["installation_status"] = "installed"
    device["last_updated"] = now.strftime("%H:%M:%S")
    device["last_seen"] = now.replace(tzinfo=None)
    device["is_online"] = True
    check_all(device)
    device["status_summary"] = "online"
    return jsonify({"ok": True, "device_id": dev_id, "role": device["role"],
                    "backup_active": device["backup_active"], "status": device["status_summary"],
                    "received_fields": len(telemetry)}), 200

@app.route("/api/devices/<device_id>/name", methods=["POST"])
def update_device_name(device_id):
    """Allow an authenticated SAFE-ELEC administrator to assign a human-readable device name."""
    if "username" not in session:
        return jsonify({"ok": False, "error": "AUTHENTICATION_REQUIRED"}), 401
    if session.get("cust_id") != "ALL":
        return jsonify({"ok": False, "error": "ADMIN_REQUIRED"}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_NAME_REQUEST"}), 400
    device_id = str(device_id).strip()[:128]
    if not _safe_elec_valid_device_id(device_id):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    device_name = str(data.get("device_name", "")).strip()[:120]
    if any(ord(ch) < 32 for ch in device_name):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_NAME"}), 400
    if not device_name:
        return jsonify({"ok": False, "error": "DEVICE_NAME_REQUIRED"}), 400
    if not _db_enabled():
        return jsonify({"ok": False, "error": "DEVICE_REGISTRY_UNAVAILABLE"}), 503
    # SAFE-ELEC owns a dedicated registry. Require its active project before
    # any name mutation; do not route this write through the AUTO IoT registry.
    if not _safe_elec_project_id():
        return jsonify({"ok": False, "error": "SAFE_ELEC_PROJECT_UNAVAILABLE"}), 503
    try:
        check = requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_devices", headers=_db_headers(), params={"device_id": "eq." + device_id, "project_id": "eq." + _safe_elec_project_id(), "select": "device_id", "limit": "1"}, timeout=8)
        check.raise_for_status()
        if not check.json():
            return jsonify({"ok": False, "error": "DEVICE_NOT_REGISTERED"}), 404
        updated = requests.patch(f"{SUPABASE_URL}/rest/v1/safe_elec_devices", headers={**_db_headers(), "Prefer": "return=representation"}, params={"device_id": "eq." + device_id, "project_id": "eq." + _safe_elec_project_id()}, json={"device_name": device_name, "updated_at": datetime.now().astimezone().isoformat()}, timeout=8)
        updated.raise_for_status()
        updated_rows = updated.json()
        if not isinstance(updated_rows, list) or not updated_rows:
            return jsonify({"ok": False, "error": "DEVICE_NOT_REGISTERED"}), 404
        return jsonify({"ok": True, "device_id": device_id, "device_name": device_name}), 200
    except (requests.RequestException, ValueError, TypeError) as exc:
        print(f"[SAFE_ELEC] device name update failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "DEVICE_NAME_UPDATE_FAILED"}), 503

@app.route("/api/devices")
def get_devices():
    if not session.get("username"):
        return jsonify({"ok": False, "error": "OWNER_AUTHENTICATION_REQUIRED"}), 401
    my_cust = session.get("cust_id", "")
    visible_devices = devices if my_cust == "ALL" else [
        d for d in devices if d["customer_id"] == my_cust
    ]
    response_devices = []
    for source_device in visible_devices:
        device = copy.deepcopy(source_device)
        if _db_enabled() and _safe_elec_registry_available:
            try:
                latest = _latest_safe_elec_telemetry(device["device_id"])
                _apply_dashboard_telemetry(device, latest)
            except requests.RequestException as exc:
                # Do not silently present worker-local values as current telemetry.
                device["telemetry_status"] = "unavailable"
                device["telemetry_received_at"] = None
                device["telemetry_age_seconds"] = None
                device["telemetry_stale"] = True
                device["is_online"] = False
                device["status_summary"] = "unavailable"
                _clear_dashboard_measurements(device)
                device["telemetry_error"] = type(exc).__name__
            except (TypeError, ValueError, KeyError) as exc:
                device["telemetry_status"] = "unavailable"
                device["telemetry_received_at"] = None
                device["telemetry_age_seconds"] = None
                device["telemetry_stale"] = True
                device["is_online"] = False
                device["status_summary"] = "unavailable"
                _clear_dashboard_measurements(device)
                device["telemetry_error"] = type(exc).__name__
        else:
            device["telemetry_status"] = "unavailable" if _db_enabled() else "unverified"
            device["telemetry_received_at"] = None
            device["telemetry_age_seconds"] = None
            device["telemetry_stale"] = True
            device["is_online"] = False
            device["status_summary"] = "unavailable" if _db_enabled() else "unverified"
            _clear_dashboard_measurements(device)
        response_devices.append(device)
    response = jsonify(response_devices)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response

@app.route("/api/report-excel")
def download_report():
    if not session.get("username"):
        return redirect("/login")
    if session.get("cust_id") != "ALL":
        return jsonify({"ok": False, "error": "ADMIN_REQUIRED"}), 403
    report = generate_excel_report()
    output = io.BytesIO(report["data"])
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=report["name"]
    )

@app.route("/login")
def login():
    err = request.args.get("err", "")
    return render_template_string("""
<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>เข้าสู่ระบบ — SAFE-ELEC</title>
<style>
* {margin: 0; padding: 0; box-sizing: border-box;}
html, body {
    width: 100%;
    height: 100%;
    min-height: 100vh;
}
body {
    background: linear-gradient(180deg, #002b5c 0%, #0052aa 50%, #002b5c 100%);
    font-family: -apple-system, BlinkMacSystemFont, sans-serif;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 5%;
    position: relative;
}
.circuit-bg {
    position: absolute;
    inset: 0;
    overflow: hidden;
    pointer-events: none;
    z-index: 0;
}
.circuit-line {
    position: absolute;
    background: linear-gradient(90deg, transparent, rgba(0, 200, 255, 0.5), transparent);
}
.circuit-line.h { width: 100%; height: 1.5px; }
.circuit-line.v { width: 1.5px; height: 100%; }
.circuit-dot {
    position: absolute;
    width: 12px; height: 12px;
    background: rgba(255, 255, 255, 0.9);
    border-radius: 50%;
    box-shadow: 0 0 10px 3px rgba(0, 200, 255, 0.5);
    z-index: 1;
}
.wrapper {
    position: relative;
    z-index: 2;
    width: 100%;
    max-width: 340px;
    text-align: center;
}
.logo-card {
    background: rgba(255, 255, 255, 0.05);
    backdrop-filter: blur(8px);
    border: 1px solid rgba(0, 200, 255, 0.15);
    border-radius: 12px;
    padding: 16px;
    margin-bottom: 28px;
    display: flex;
    align-items: center;
    justify-content: center;
}
.logo-img {
    max-width: 100%;
    width: 100%;
    height: auto;
    display: block;
    object-fit: contain;
}
.login-title {
    font-size: 22px;
    color: #fff;
    margin-bottom: 28px;
    line-height: 1.35;
}
.safe-blue { color: #94d4ff; }
input {
    width: 100%;
    padding: 14px 16px;
    margin: 8px 0;
    border-radius: 10px;
    border: none;
    background: rgba(10, 30, 60, 0.45);
    color: #fff;
    font-size: 16px;
    outline: none;
}
input::placeholder { color: #fff; opacity: 1; }
button {
    width: 100%;
    padding: 14px;
    background: linear-gradient(90deg, #00d87c, #00e888);
    border: none;
    border-radius: 10px;
    color: #002b5c;
    font-size: 18px;
    font-weight: bold;
    margin-top: 6px;
    cursor: pointer;
}
button:active { transform: scale(0.97); }
.err {
    color: #ff6b6b;
    text-align: center;
    margin-top: 12px;
    font-size: 14px;
}
</style>
</head>
<body>
    <div class="circuit-bg">
        <div class="circuit-line h" style="top: 10%;"></div>
        <div class="circuit-line h" style="top: 22%;"></div>
        <div class="circuit-line h" style="top: 40%;"></div>
        <div class="circuit-line h" style="top: 60%;"></div>
        <div class="circuit-line h" style="top: 78%;"></div>
        <div class="circuit-line v" style="left: 5%;"></div>
        <div class="circuit-line v" style="left: 18%;"></div>
        <div class="circuit-line v" style="left: 44%;"></div>
        <div class="circuit-line v" style="left: 56%;"></div>
        <div class="circuit-line v" style="left: 82%;"></div>
        <div class="circuit-line v" style="left: 95%;"></div>
    </div>

    <div class="circuit-dot" style="top: 10%; left: 5%;"></div>
    <div class="circuit-dot" style="top: 10%; left: 44%;"></div>
    <div class="circuit-dot" style="top: 10%; left: 56%;"></div>
    <div class="circuit-dot" style="top: 10%; left: 82%;"></div>
    <div class="circuit-dot" style="top: 22%; left: 5%;"></div>
    <div class="circuit-dot" style="top: 22%; left: 44%;"></div>
    <div class="circuit-dot" style="top: 22%; left: 56%;"></div>
    <div class="circuit-dot" style="top: 22%; left: 82%;"></div>
    <div class="circuit-dot" style="top: 40%; left: 5%;"></div>
    <div class="circuit-dot" style="top: 40%; left: 44%;"></div>
    <div class="circuit-dot" style="top: 40%; left: 56%;"></div>
    <div class="circuit-dot" style="top: 40%; left: 82%;"></div>
    <div class="circuit-dot" style="top: 60%; left: 5%;"></div>
    <div class="circuit-dot" style="top: 60%; left: 44%;"></div>
    <div class="circuit-dot" style="top: 60%; left: 56%;"></div>
    <div class="circuit-dot" style="top: 60%; left: 82%;"></div>
    <div class="circuit-dot" style="top: 78%; left: 5%;"></div>
    <div class="circuit-dot" style="top: 78%; left: 44%;"></div>
    <div class="circuit-dot" style="top: 78%; left: 56%;"></div>
    <div class="circuit-dot" style="top: 78%; left: 82%;"></div>

    <div class="wrapper">
        <div class="logo-card">
            <img src="https://raw.githubusercontent.com/kidairhotmailcom-ui/safeelec-mini-server/main/119B2CA8-7BC5-4D30-9735-5200A647A172.png" alt="PNS" class="logo-img">
        </div>

        <div class="login-title">
               🔐 <span class="safe-blue">SAFE-ELEC</span> Smart Energy System
        </div>

        <form method="post" action="/do_login">
            <input type="text" name="username" placeholder="ชื่อผู้ใช้" required>
            <input type="password" name="password" placeholder="รหัสผ่าน" required>
            <button type="submit">เข้าสู่ระบบ</button>
            {% if err %}<div class="err">{{err}}</div>{% endif %}
        </form>
    </div>
</body>
</html>
""", err=err)
@app.route("/do_login", methods=["POST"])
def do_login():
    username = request.form.get("username", "").strip()[:128]
    password = request.form.get("password", "")
    now = time.monotonic()
    key = (request.remote_addr or "unknown", username)
    attempts = _LOGIN_FAILURES.get(key, [])
    attempts = [stamp for stamp in attempts if now - stamp < _LOGIN_WINDOW_SECONDS]
    if len(attempts) >= _LOGIN_MAX_FAILURES:
        return jsonify({"ok": False, "error": "LOGIN_RATE_LIMITED",
                        "retry_after_seconds": max(1, int(_LOGIN_WINDOW_SECONDS - (now - attempts[0])))}), 429
    configured_password = USER_DB.get(username, {}).get("password", "")
    if configured_password and hmac.compare_digest(configured_password.encode("utf-8"), password.encode("utf-8")):
        _LOGIN_FAILURES.pop(key, None)
        session.clear()
        session["username"] = username
        session["cust_id"] = USER_DB[username]["customer_id"]
        session["name"] = USER_DB[username]["name"]
        return redirect("/dashboard")
    attempts.append(now)
    _LOGIN_FAILURES[key] = attempts
    return redirect("/login?err=ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@app.route("/dashboard")
def dashboard():
    if "username" not in session:
        return redirect("/login")
    return render_template_string("""
<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SAFE-ELEC PLATFORM</title>
<style>
*{margin:0;padding:0;box-sizing:border-box;font-family:sans-serif}
body{background:#0f1629;color:#fff;padding:16px}
h1{text-align:center;color:#6cf;margin-bottom:4px}
.ver{text-align:center;color:#8ac;margin-bottom:8px}
.user-bar{text-align:right;margin-bottom:12px;padding:8px 12px;background:#1a2342;border-radius:8px;font-size:14px}
.user-bar a{color:#f66;text-decoration:none;margin-left:12px}
.tabs{display:flex;max-width:450px;margin:0 auto 12px;border-radius:10px;background:#1a2342;padding:4px}
.tab{flex:1;padding:10px 0;text-align:center;border-radius:8px;cursor:pointer;font-weight:bold;transition:all .2s}
.tab.inactive{background:transparent;color:#8ac}
.tab.active.mini{background:#2f9;color:#032}
.tab.active.full{background:#48f;color:#fff}
.search-box{max-width:520px;margin:0 auto 12px}
.search-input-wrap{position:relative}
.search-input-wrap input{width:100%;padding:12px 12px 12px 40px;border-radius:10px;border:none;background:#1a2342;color:#fff;font-size:15px}
.search-icon{position:absolute;left:12px;top:50%;transform:translateY(-50%);color:#8ac}
.result-info{margin:8px 4px;color:#8ac;font-size:13px}
.result-info b{color:#fff}
.card{background:#1a2342;border-radius:16px;padding:16px;margin-bottom:16px;border:1px solid #2a3b63}
.card.online{border-left:4px solid #4f9}
.card.warning{border-left:4px solid #fa4}
.card.critical{border-left:4px solid #f44;background:#251a30}
.card.offline{border-left:4px solid #666;opacity:0.85}
.name{font-size:17px;font-weight:bold;color:#c9f;margin-bottom:8px}
.meta{font-size:13px;color:#aaa;margin-bottom:10px}
.badge{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;margin-left:8px;font-weight:bold}
.badge-master{background:#2f9;color:#032}
.badge-backup{background:#48f;color:#fff}
.badge-active{background:#f44;color:#fff}
.section{margin:12px 0;padding:12px;border-radius:10px;background:#0f1f3f}
.row{margin:5px 0;font-size:14px;line-height:1.5}
.ok{color:#4f9}
.warn{color:#fa4}
.dang{color:#f44}
.fbox{border:1px solid #f44;background:#2e1515;padding:12px;border-radius:8px;margin:10px 0}
.gnd-ok{border-left:3px solid #4f9;padding-left:10px}
.gnd-warn{border-left:3px solid #fa4;padding-left:10px}
.gnd-fail{border-left:3px solid #f44;padding-left:10px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-top:10px}
.item{padding:8px 10px;border-radius:6px;background:#1e2b4d;font-size:13px}
.hidden{display:none !important}
.no-result{text-align:center;padding:40px 20px;color:#8ac}
.btn-report{display:inline-block;margin-left:10px;padding:6px 12px;background:#2f9;color:#032;border-radius:6px;text-decoration:none;font-weight:bold;font-size:13px}
</style>
</head>
<body>
<h1>⚡ SAFE-ELEC Smart Energy System</h1>
<div class="ver">รองรับระบบคู่ขนาน ESP — ตัวหลักเสีย สำรองทำงานแทนทันที ✅</div>
<div class="user-bar">
  👤 {{session['name']}}
  <a href="/api/report-excel" class="btn-report">📊 ดาวน์โหลดรายงาน</a>
  <a href="/logout">ออกจากระบบ</a>
</div>
<div class="tabs">
  <div class="tab active mini" id="tab-mini" onclick="setView('mini')">🟢 มินิ</div>
  <div class="tab inactive full" id="tab-full" onclick="setView('full')">🔵 เต็มระบบ</div>
</div>
<div class="search-box">
  <div class="search-input-wrap">
    <span class="search-icon">🔍</span>
    <input id="q" placeholder="ค้นหา...">
  </div>
  <div id="result-info" class="result-info"></div>
</div>
<div id="list"></div>
<script>
let all = [];
let currentView = 'mini';
const CONFIG_SITE_TYPES = """ + json.dumps(CONFIG["SITE_TYPES"], ensure_ascii=False) + """;

async function load(){
  try {
    const res = await fetch('/api/devices', {cache: 'no-store'});
    if (!res.ok) throw new Error('HTTP ' + res.status);
    all = await res.json();
    applyFilterAndRender();
  } catch (err) {
    document.getElementById('result-info').textContent = 'โหลดข้อมูลเซ็นเซอร์ไม่สำเร็จ — กำลังลองใหม่';
  }
}
function telemetryLabel(d){
  if(d.telemetry_status==='live') return '🟢 ข้อมูลล่าสุด ' + d.telemetry_age_seconds + ' วินาที';
  if(d.telemetry_status==='stale') return '🔴 ข้อมูลค้าง ' + (d.telemetry_age_seconds ?? '-') + ' วินาที';
  if(d.telemetry_status==='no_data') return '⚪ ยังไม่มีข้อมูลจากอุปกรณ์';
  if(d.telemetry_status==='unavailable') return '⚠️ อ่านฐานข้อมูลไม่ได้';
  return '⚪ ยังยืนยันเวลาข้อมูลไม่ได้';
}
function setView(view){
  currentView = view;
  document.getElementById('tab-mini').className = view==='mini'?'tab active mini':'tab inactive';
  document.getElementById('tab-full').className = view==='full'?'tab active full':'tab inactive';
  applyFilterAndRender();
}
function getIcon(d){
  const m={online:'🟢',warning:'🟡',critical:'🔴',offline:'⚫'};
  return m[d.status_summary]||'❓';
}
function getBadge(d){
  if(d.backup_active) return '<span class="badge badge-active">⚡ ทำงานแทน</span>';
  if(d.role==='MASTER') return '<span class="badge badge-master">ตัวหลัก</span>';
  if(d.role==='BACKUP') return '<span class="badge badge-backup">สำรอง</span>';
  return '';
}
function getSensorIcon(s){
  if(s.ok===true) return '✅';
  if(s.ok===false) return '❌';
  return '⏳';
}
function matchDevice(d, kw){
  if(!kw) return true;
  const typeLabel = CONFIG_SITE_TYPES[d.site_type] || d.site_type;
  const searchText = [
    d.device_id, d.site_name, d.customer_id, d.province, typeLabel,
    d.status_summary, d.is_online ? 'ออนไลน์' : 'ออฟไลน์',
    d.current_temp+'', d.humidity+'', d.role||''
  ].join(' ').toLowerCase();
  return searchText.includes(kw);
}
function applyFilterAndRender(){
  const kw = document.getElementById('q').value.trim().toLowerCase();
  let filtered = all.filter(d => matchDevice(d, kw));
  if (!kw) {
    document.getElementById('result-info').innerHTML =
      `แสดง <b>${filtered.length}</b> อุปกรณ์ · ออนไลน์ <b>${all.filter(d => d.is_online).length}</b> รายการ`;
  } else {
    document.getElementById('result-info').innerHTML = 
      `พบ <b>${filtered.length}</b> จากทั้งหมด <b>${all.length}</b> รายการ`;
  }
  render(filtered);
}
function render(list){
  if(list.length === 0){
    document.getElementById('list').innerHTML = `<div class="no-result">ไม่พบอุปกรณ์ในรายการ</div>`;
    return;
  }
  document.getElementById('list').innerHTML = list.map(d=>`
    <div class="card ${d.status_summary}">
      <div class="name">${getIcon(d)} ${d.device_id} — ${d.site_name} ${getBadge(d)}</div>
      <div class="meta">🏢 ${d.customer_id} | 📍 ${d.province} | ⏰ ${d.last_updated}<br>📡 ${telemetryLabel(d)}</div>
      ${!d.partner_online && d.role==='MASTER'?'<div class="fbox">⚠️ ไม่พบคู่ขนาน — ตรวจสอบตัวสำรอง</div>':''}
      ${d.backup_active?'<div class="fbox">⚡ ตัวหลักขาดการติดต่อ — สำรองกำลังทำงานแทน</div>':''}
      ${d.fault_list.length>0?`<div class="fbox"><b>⚠️ พบ ${d.fault_list.length} ปัญหา</b>${d.fault_list.map(f=>`<div class="row">${f}</div>`).join('')}</div>`:''}
      
      <div class="${currentView!=='mini'?'hidden':''}">
        <div class="section">
          <b>🔧 ควบคุมรีเลย์</b>
          <div class="grid" style="grid-template-columns: repeat(3,1fr);gap:8px;margin-top:10px;">
            <button onclick="toggleRelay('${d.device_id}','z1')" id="btn-${d.device_id}-z1" style="padding:10px;background:${d.relay_state?.z1!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 1</button>
            <button onclick="toggleRelay('${d.device_id}','z2')" id="btn-${d.device_id}-z2" style="padding:10px;background:${d.relay_state?.z2!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 2</button>
            <button onclick="toggleRelay('${d.device_id}','z3')" id="btn-${d.device_id}-z3" style="padding:10px;background:${d.relay_state?.z3!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 3</button>
            <button onclick="toggleRelay('${d.device_id}','z4')" id="btn-${d.device_id}-z4" style="padding:10px;background:${d.relay_state?.z4!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 4</button>
            <button onclick="toggleRelay('${d.device_id}','z5')" id="btn-${d.device_id}-z5" style="padding:10px;background:${d.relay_state?.z5!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 5</button>
            <button onclick="toggleRelay('${d.device_id}','z6')" id="btn-${d.device_id}-z6" style="padding:10px;background:${d.relay_state?.z6!==false?'#2f9':'#f44'};color:#000;border:none;border-radius:6px;cursor:pointer;font-weight:bold;">โซน 6</button>
  </div>
</div>
                <b>📊 ตรวจสอบอุปกรณ์วัด</b>
          <div class="grid">
            ${Object.entries(d.sensors)
              .filter(([k]) => k.startsWith('sens_'))
              .map(([k, s]) => `
                <div class="item ${s.ok === true ? 'ok' : s.ok === false ? 'dang' : 'warn'}">
                  ${getSensorIcon(s)} ${s.name}<br><b>${s.value}${s.unit ? " " + s.unit : ""}</b>
                </div>`
              ).join('')}
          </div>
        </div>
      </div>
    </div>
  `).join('');
}
async function toggleRelay(deviceId, zone) {
  const res = await fetch(`/api/command?device_id=${deviceId}`);
  const cmd = await res.json();
  const newState = !cmd[zone];
  await fetch('/api/command/set', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({device_id:deviceId, zone:zone, state:newState})
  });
  alert(`${zone.toUpperCase()} → ${newState?'✅ เปิดแล้ว':'❌ ปิดแล้ว'}`);
  location.reload();
}
load();
document.getElementById('q').addEventListener('input', applyFilterAndRender);
setInterval(load, 5000);
</script>
</body>
</html>
""")
relay_state = {
    "SAFE-001": {"z1": True, "z2": True, "z3": True, "z4": True, "z5": True, "z6": True},
    "SAFE-001-BAK": {"z1": True, "z2": True, "z3": True, "z4": True, "z5": True, "z6": True},
}
@app.route("/api/command/set", methods=["POST"])
def set_command():
    auth_error = _safe_elec_owner_session_required()
    if auth_error:
        return auth_error
    data = request.get_json(force=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_COMMAND"}), 400
    dev_id = data.get("device_id")
    zone = data.get("zone")
    state = data.get("state")
    record = _safe_elec_device_record(dev_id) if isinstance(dev_id, str) else None
    if not record or record.get("installation_status") != "installed":
        return jsonify({"ok": False, "error": "DEVICE_NOT_INSTALLED"}), 403
    if zone not in ("z1", "z2", "z3", "z4", "z5", "z6") or not isinstance(state, bool):
        return jsonify({"ok": False, "error": "INVALID_COMMAND"}), 400
    if dev_id in relay_state and zone in relay_state[dev_id]:
        relay_state[dev_id][zone] = state
        return jsonify({"ok": True, zone: state})
    return jsonify({"ok": False, "error": "ไม่พบอุปกรณ์หรือโซน"}), 404

# --- API ส่งคำสั่งให้ ESP ---
@app.route("/api/command", methods=["GET"])
@device_api_required
def get_command():
    import hashlib, json
    dev_id = request.args.get("device_id", "").strip()
    record = _safe_elec_device_record(dev_id) if dev_id else None
    if not record or record.get("installation_status") != "installed":
        return jsonify({"ok": False, "error": "DEVICE_NOT_INSTALLED"}), 403
    s = relay_state.get(dev_id)
    if s is None:
        return jsonify({"ok": False, "error": "COMMAND_STATE_NOT_FOUND"}), 404
    hash_str = json.dumps(s, sort_keys=True)
    cmd_hash = hashlib.md5(hash_str.encode()).hexdigest()[:8]
    return jsonify({
        "cmd_hash": cmd_hash,
        "z1": s.get("z1", True),
        "z2": s.get("z2", True),
        "z3": s.get("z3", True),
        "z4": s.get("z4", True),
        "z5": s.get("z5", True),
        "z6": s.get("z6", True)
    })
  # --- API ส่งคำสั่งให้ ESP32 ด้วย Device Token ---
@app.route("/api/device/command", methods=["GET"])
@device_api_required
def get_device_command():

    import hashlib

    dev_id = request.args.get("device_id", "").strip()
    record = _safe_elec_device_record(dev_id)
    if not record or record.get("installation_status") != "installed":
        return jsonify({"ok": False, "error": "DEVICE_NOT_INSTALLED"}), 403
    s = relay_state.get(dev_id)

    if s is None:
        return jsonify({
            "ok": False,
            "error": "DEVICE_NOT_FOUND"
        }), 404

    hash_str = json.dumps(s, sort_keys=True)
    cmd_hash = hashlib.md5(hash_str.encode()).hexdigest()[:8]

    return jsonify({
        "ok": True,
        "device_id": dev_id,
        "cmd_hash": cmd_hash,
        "z1": s.get("z1", True),
        "z2": s.get("z2", True),
        "z3": s.get("z3", True),
        "z4": s.get("z4", True),
        "z5": s.get("z5", True),
        "z6": s.get("z6", True)
    })  
@app.route("/admin/test-email")
def test_email():
    if not session.get("username"):
        return jsonify({"ok": False, "error": "OWNER_AUTHENTICATION_REQUIRED"}), 401
    if session.get("cust_id") != "ALL":
        return jsonify({"ok": False, "error": "ADMIN_REQUIRED"}), 403
    
    report = generate_excel_report()
    success = send_email_alert(
        "📋 ทดสอบส่งรายงาน SAFE-ELEC",
        "สวัสดีครับ!\n\nนี่คืออีเมลทดสอบจากระบบ SAFE-ELEC ✅\n\nไฟล์แนบคือรายงานสรุปข้อมูลระบบครับ\n\nขอแสดงความนับถือ\nทีมงาน SAFE-ELEC",
        attach_file=report
    )
    
    if success:
        return "✅ ส่งอีเมลสำเร็จ! เช็คกล่องขาเข้าของคุณได้เลยครับ (ถ้าไม่เจอ ดูที่จดหมายขยะด้วยนะ)"
    else:
        return "❌ ส่งไม่สำเร็จ — ตรวจสอบค่า EMAIL_TO, EMAIL_FROM และ SMTP_PASS ใน Environment Variables ที่ Render"
# ==================================================
# ระบบ OTA UPDATE — เริ่ม
# ==================================================
import os
from flask import send_from_directory

FIRMWARE_FOLDER = "firmware"
os.makedirs(FIRMWARE_FOLDER, exist_ok=True)

FIRMWARE_INFO = {
    "version": "1.0.0",
    "filename": "firmware_v1.0.0.bin",
    "release_date": "2026-10-17",
    "changelog": "- เวอร์ชันเริ่มต้นระบบ OTA\n- รองรับอุปกรณ์หลัก-สำรอง"
}

device_ota_status = {}

@app.route("/api/ota/check", methods=["GET"])
def ota_check():
    return jsonify({
        "ok": False,
        "error": "LEGACY_OTA_DISABLED",
        "message": "Firmware updates require JARVIS signed authorization."
    }), 410

@app.route("/api/ota/download/<filename>", methods=["GET"])
def ota_download(filename):
    return jsonify({
        "ok": False,
        "error": "LEGACY_OTA_DISABLED",
        "message": "Unsigned firmware downloads are blocked."
    }), 410

@app.route("/api/ota/result", methods=["POST"])
def ota_result():
    return jsonify({
        "ok": False,
        "error": "LEGACY_OTA_DISABLED",
        "message": "Unsigned OTA result callbacks are not accepted."
    }), 410

@app.route("/api/ota/status", methods=["GET"])
def ota_status():
    return jsonify({
        "ok": False,
        "error": "LEGACY_OTA_DISABLED",
        "managed_by": "PETCHNIKKA-JARVIS-CORE"
    }), 410

@app.route("/ota")
def ota_page():
    if "username" not in session:
        return redirect("/login")
    return render_template_string("""
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>จัดการอัปเดตเฟิร์มแวร์ OTA</title>
        <style>
            body { font-family: sans-serif; padding: 20px; max-width: 900px; margin: 0 auto; background: #0f1629; color: #fff; }
            h1 { color: #6cf; }
            .box { background: #1a2342; padding: 16px; border-radius: 12px; margin: 12px 0; border: 1px solid #2a3b63; }
            table { width: 100%; border-collapse: collapse; margin-top: 10px; }
            th, td { padding: 10px; text-align: left; border-bottom: 1px solid #2a3b63; }
            th { background: #1e2b4d; color: #94ccff; }
            .ok { color: #4f9; }
            .pending { color: #fa4; }
            .fail { color: #f44; }
            pre { background: #0f1f3f; padding: 10px; border-radius: 6px; white-space: pre-wrap; }
            code { background: #0f1f3f; padding: 2px 6px; border-radius: 4px; color: #94d4ff; }
        </style>
    </head>
    <body>
        <h1>🔧 ระบบจัดการอัปเดตเฟิร์มแวร์ (OTA)</h1>

        <div class="box">
            <h3>📦 เวอร์ชันล่าสุด ปัจจุบัน</h3>
            <p><strong>เวอร์ชัน:</strong> {{ info.version }}</p>
            <p><strong>ไฟล์:</strong> <code>{{ info.filename }}</code></p>
            <p><strong>วันที่เผยแพร่:</strong> {{ info.release_date }}</p>
            <p><strong>รายการเปลี่ยนแปลง:</strong></p>
            <pre>{{ info.changelog }}</pre>
        </div>

        <div class="box">
            <h3>📊 สถานะอุปกรณ์</h3>
            <p>อุปกรณ์ทั้งหมด: {{ devices|length }} เครื่อง</p>
            <table>
                <tr>
                    <th>รหัสอุปกรณ์</th>
                    <th>เวอร์ชันปัจจุบัน</th>
                    <th>สถานะ</th>
                    <th>ตรวจสอบล่าสุด</th>
                </tr>
                {% for id, d in devices.items() %}
                <tr>
                    <td>{{ id }}</td>
                    <td>v{{ d.current_version }}</td>
                    <td>
                        {% if d.status == 'up_to_date' %}
                        <span class="ok">✅ ทันสมัย</span>
                        {% elif d.status == 'pending' %}
                        <span class="pending">⏳ รออัปเดต</span>
                        {% elif d.status == 'success' %}
                        <span class="ok">✅ อัปเดตสำเร็จ</span>
                        {% elif d.status == 'failed' %}
                        <span class="fail">❌ อัปเดตไม่สำเร็จ</span>
                        {% else %}
                        {{ d.status }}
                        {% endif %}
                    </td>
                    <td>{{ d.last_check or '-' }}</td>
                </tr>
                {% else %}
                <tr><td colspan="4" style="text-align:center; color:#8ac;">ยังไม่มีอุปกรณ์เชื่อมต่อ</td></tr>
                {% endfor %}
            </table>
        </div>

        <div class="box">
            <h3>🔒 Firmware OTA ผ่าน JARVIS</h3>
            <p>การอัปโหลดและอนุมัติ Firmware ต้องดำเนินการผ่าน PETCHNIKKA JARVIS CORE เท่านั้น</p>
            <p>ระบบจะตรวจลายเซ็น ES256, Device ID, Role, Nonce, วันหมดอายุ และ SHA-256 ก่อนอนุญาตให้บอร์ดดาวน์โหลด</p>
            <p><a href="https://petchnikka-jarvis-core.onrender.com/command-center" target="_blank" rel="noopener">เปิด JARVIS Command Center</a></p>
        </div>
    </body>
    </html>
    """, info=FIRMWARE_INFO, devices=device_ota_status)
# ==================================================
# สิ้นสุดระบบ OTA UPDATE
# ==================================================

# ==================================================
# JARVIS SIGNED FIRMWARE DEVICE BRIDGE
# Uses existing JARVIS_INTEGRATION_TOKEN and existing device credentials.
# ==================================================
def _safe_elec_ota_device_authorized(device_id, required_site_type=None):
    # Require both an active credential and a currently installed SAFE-ELEC registry row.
    # This blocks stale credentials for removed, awaiting-installation, or retired devices.
    if not device_id or not _db_enabled() or not _safe_elec_project_id():
        return False
    if not _safe_elec_device_record(device_id):
        return False
    try:
        params = {
            "device_id": f"eq.{device_id}",
            "project_id": f"eq.{_safe_elec_project_id()}",
            "installation_status": "eq.installed",
            "select": "device_id,installation_status,site_type",
            "limit": "1",
        }
        if required_site_type:
            params["site_type"] = "eq." + required_site_type
        response = requests.get(
            f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
            headers=_db_headers(), params=params, timeout=8,
        )
        response.raise_for_status()
        rows = response.json()
        return bool(rows) and (
            required_site_type is None or rows[0].get("site_type") == required_site_type
        )
    except requests.RequestException as exc:
        print(f"[SAFE_ELEC] OTA registry authorization failed: {type(exc).__name__}")
        return False

def _safe_elec_valid_update_id(update_id):
    return (isinstance(update_id, str) and 1 <= len(update_id) <= 128
            and all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in update_id))


def _jarvis_firmware_proxy(method, path, payload=None, device_token=None, binary=False):
    if not JARVIS_INTEGRATION_TOKEN or len(JARVIS_INTEGRATION_TOKEN) < 32:
        return None, 503, {"ok": False, "error": "JARVIS_INTEGRATION_NOT_CONFIGURED"}
    if not isinstance(device_token, str) or len(device_token) < 32 or len(device_token) > 256:
        return None, 401, {"ok": False, "error": "INVALID_DEVICE_CREDENTIAL"}
    headers = {
        "Authorization": "Bearer " + JARVIS_INTEGRATION_TOKEN,
        "X-Device-Token": device_token,
        "Accept": "application/octet-stream" if binary else "application/json",
    }
    try:
        response = requests.request(
            method, JARVIS_CORE_API_URL + path, headers=headers,
            json=payload if payload is not None else None,
            timeout=(8, 45 if binary else 15), allow_redirects=False
        )
        if binary and response.ok:
            return response, response.status_code, None
        try:
            body = response.json()
        except Exception:
            body = {"ok": False, "error": "JARVIS_INVALID_RESPONSE"}
        return response, response.status_code, body
    except requests.Timeout:
        return None, 504, {"ok": False, "error": "JARVIS_REQUEST_TIMEOUT"}
    except requests.RequestException:
        return None, 502, {"ok": False, "error": "JARVIS_CONNECTION_FAILED"}


@app.route("/api/jarvis/v1/firmware/pending", methods=["GET"])
@device_api_required
def jarvis_firmware_pending():
    device_id = request.args.get("device_id", "").strip()
    if not _safe_elec_ota_device_authorized(device_id):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/device/" + quote(device_id, safe="") + "/pending",
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/claim", methods=["POST"])
@device_api_required
def jarvis_firmware_claim():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_REQUEST"}), 400
    device_id = str(data.get("device_id", "")).strip()
    if not _safe_elec_ota_device_authorized(device_id) or not _safe_elec_valid_update_id(data.get("update_id")):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/device/" + quote(device_id, safe="") + "/claim",
        {"update_id": data.get("update_id")},
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/status", methods=["POST"])
@device_api_required
def jarvis_firmware_status():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_REQUEST"}), 400
    device_id = str(data.get("device_id", "")).strip()
    if not _safe_elec_ota_device_authorized(device_id) or not _safe_elec_valid_update_id(data.get("update_id")):
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/device/" + quote(device_id, safe="") + "/status",
        {"device_id": device_id, "update_id": data.get("update_id"),
         "status": data.get("status"), "message": data.get("message", "")},
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/download/<update_id>", methods=["GET"])
@device_api_required
def jarvis_firmware_download(update_id):
    device_id = request.args.get("device_id", "").strip()
    if not _safe_elec_ota_device_authorized(device_id) or not _safe_elec_valid_update_id(update_id):
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_DOWNLOAD_REQUEST"}), 400
    upstream, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/device/" + quote(device_id, safe="") +
        "/download/" + update_id,
        device_token=request.headers.get("X-Device-Token", ""), binary=True
    )
    if status != 200 or upstream is None:
        return jsonify(body or {"ok": False, "error": "FIRMWARE_DOWNLOAD_FAILED"}), status
    firmware = upstream.content
    if not firmware or len(firmware) > 0x140000:
        return jsonify({"ok": False, "error": "FIRMWARE_SIZE_INVALID"}), 502
    return Response(firmware, status=200, mimetype="application/octet-stream",
        headers={"Content-Length": str(len(firmware)), "Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"})




@app.route("/api/jarvis/v1/firmware/backup/pending", methods=["GET"])
@device_api_required
def jarvis_firmware_backup_pending():
    device_id = request.args.get("device_id", "").strip()
    if device_id != "SAFE-001" or not _safe_elec_ota_device_authorized(device_id, required_site_type="main"):
        return jsonify({"ok": False, "error": "MASTER_BRIDGE_ONLY"}), 403
    _, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/bridge/backup/pending?device_id=SAFE-001",
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/backup/claim", methods=["POST"])
@device_api_required
def jarvis_firmware_backup_claim():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_REQUEST"}), 400
    device_id = str(data.get("device_id", "")).strip()
    if device_id != "SAFE-001" or not _safe_elec_ota_device_authorized(device_id, required_site_type="main") or not _safe_elec_valid_update_id(data.get("update_id")):
        return jsonify({"ok": False, "error": "MASTER_BRIDGE_ONLY"}), 403
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/bridge/backup/claim",
        {"device_id": device_id, "update_id": data.get("update_id")},
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/backup/status", methods=["POST"])
@device_api_required
def jarvis_firmware_backup_status():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_REQUEST"}), 400
    device_id = str(data.get("device_id", "")).strip()
    if device_id != "SAFE-001" or not _safe_elec_ota_device_authorized(device_id, required_site_type="main") or not _safe_elec_valid_update_id(data.get("update_id")):
        return jsonify({"ok": False, "error": "MASTER_BRIDGE_ONLY"}), 403
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/bridge/backup/status",
        {"device_id": device_id, "update_id": data.get("update_id"),
         "status": data.get("status"), "message": data.get("message", "")},
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/backup/download/<update_id>", methods=["GET"])
@device_api_required
def jarvis_firmware_backup_download(update_id):
    device_id = request.args.get("device_id", "").strip()
    if device_id != "SAFE-001" or not _safe_elec_ota_device_authorized(device_id, required_site_type="main") or not _safe_elec_valid_update_id(update_id):
        return jsonify({"ok": False, "error": "MASTER_BRIDGE_ONLY"}), 403
    upstream, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/bridge/backup/download/" +
        update_id + "?device_id=SAFE-001",
        device_token=request.headers.get("X-Device-Token", ""), binary=True
    )
    if status != 200 or upstream is None:
        return jsonify(body or {"ok": False, "error": "BACKUP_FIRMWARE_DOWNLOAD_FAILED"}), status
    firmware = upstream.content
    if not firmware or len(firmware) > 0x140000:
        return jsonify({"ok": False, "error": "BACKUP_FIRMWARE_SIZE_INVALID"}), 502
    return Response(firmware, status=200, mimetype="application/octet-stream",
        headers={"Content-Length": str(len(firmware)), "Cache-Control": "no-store",
                 "X-Content-Type-Options": "nosniff"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
