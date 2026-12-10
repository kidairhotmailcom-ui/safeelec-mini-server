from flask import Flask, request, jsonify, render_template_string, session, redirect, url_for, send_file, Response
from flask_cors import CORS
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BANGKOK_TZ = ZoneInfo('Asia/Bangkok')

def _now_bangkok():
    return datetime.now(timezone.utc).astimezone(BANGKOK_TZ)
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
import math
import re
import time
import threading
from functools import wraps

# ==============================
# SAFE-ELEC DEVICE AUTHENTICATION
# ==============================

# JARVIS is the sole credential authority. SAFE-ELEC stores only JARVIS-synchronized hashes.
JARVIS_INTEGRATION_TOKEN = os.environ.get("JARVIS_INTEGRATION_TOKEN", "").strip()
JARVIS_CORE_API_URL = os.environ.get("JARVIS_CORE_API_URL", "https://petchnikka-jarvis-core.onrender.com").strip().rstrip("/")

# SAFE-ELEC owns its project, device registry, credentials and telemetry.
# IoT Core is optional and linked only through an explicit mapping table.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SAFE_ELEC_PROJECT_KEY = os.environ.get("SAFE_ELEC_PROJECT_KEY", "safe-elec-v4-2")
_safe_elec_project_cache = {"id": None, "checked_at": 0}
_safe_elec_registry_last_sync = 0

def _db_headers():
    return {"apikey": SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}", "Content-Type": "application/json"}

def _db_enabled():
    return bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)

def _safe_elec_project_id(timeout=8):
    if not _db_enabled(): return None
    if time.time() - _safe_elec_project_cache["checked_at"] < 30: return _safe_elec_project_cache["id"]
    try:
        res=requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_projects",headers=_db_headers(),
          params={"project_key":f"eq.{SAFE_ELEC_PROJECT_KEY}","status":"eq.active","select":"id","limit":"1"},timeout=timeout)
        res.raise_for_status(); rows=res.json(); project_id=rows[0]["id"] if rows else None
        _safe_elec_project_cache.update({"id":project_id,"checked_at":time.time()}); return project_id
    except Exception as exc:
        _safe_elec_project_cache.update({"id":None,"checked_at":time.time()})
        print(f"[SAFE_ELEC] project lookup failed: {type(exc).__name__}"); return None

def _safe_elec_device_record(device_key):
    if not _db_enabled() or not _safe_elec_project_id(): return None
    try:
        res=requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_device_credentials",headers=_db_headers(),
          params={"device_id":f"eq.{device_key}","is_active":"eq.true","select":"device_id,token_hash,previous_token_hash,is_active","limit":"1"},timeout=8)
        res.raise_for_status(); rows=res.json(); return rows[0] if rows else None
    except Exception as exc:
        print(f"[SAFE_ELEC] credential lookup failed: {type(exc).__name__}"); return None

def _safe_elec_token_valid(device_key, token):
    record=_safe_elec_device_record(device_key)
    if not record or not record.get("is_active"): return False
    digest=hashlib.sha256(token.encode("utf-8")).hexdigest()
    accepted_hashes=(record.get("token_hash"),record.get("previous_token_hash"))
    return any(value and hmac.compare_digest(digest,value) for value in accepted_hashes)

def sync_safe_elec_device_registry(timeout=8):
    global _safe_elec_registry_last_sync
    if not _db_enabled() or time.time()-_safe_elec_registry_last_sync<30: return
    project_id = _safe_elec_project_id(timeout=timeout)
    if not project_id: return
    try:
        mapping_res=requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_iot_core_mappings",headers=_db_headers(),
          params={"safe_elec_project_id":f"eq.{project_id}","mapping_status":"eq.active","select":"device_id"},timeout=timeout)
        mapping_res.raise_for_status()
        device_keys=[row.get("device_id") for row in mapping_res.json() if row.get("device_id")]
        if not device_keys:
            _safe_elec_registry_last_sync=time.time()
            print("[SAFE_ELEC] registry synced: 0 mapped device(s)")
            return
        device_filter="in.("+",".join(device_keys)+")"
        res=requests.get(f"{SUPABASE_URL}/rest/v1/safe_elec_devices",headers=_db_headers(),
          params={"device_id":device_filter,"select":"device_id,customer_id,site_name,province,site_type,is_online,last_seen,last_payload","order":"created_at.asc"},timeout=timeout)
        res.raise_for_status(); rows=res.json()
        for row in rows:
            key=row["device_id"]; dev=next((item for item in devices if item.get("device_id")==key),None)
            if dev is None:
                dev=copy.deepcopy(TEMPLATE); dev["device_id"]=key; devices.append(dev)
            dev["customer_id"]=row.get("customer_id") or dev.get("customer_id")
            dev["site_name"]=row.get("site_name") or key; dev["province"]=row.get("province") or ""
            dev["site_type"]=row.get("site_type") or ""
            dev["role"]="MASTER" if dev["site_type"]=="main" else "BACKUP" if dev["site_type"]=="backup" else "STANDALONE"
            # Rehydrate nested sensor and relay state from persisted telemetry after process restarts.
            seen=row.get("last_seen")
            if seen:
                _apply_dashboard_telemetry(dev, {"payload": row.get("last_payload") or {}, "received_at": seen})
            else:
                _apply_dashboard_telemetry(dev, None)
            online_now=bool(dev.get("is_online"))
            if bool(row.get("is_online")) != online_now:
                try:
                    requests.patch(f"{SUPABASE_URL}/rest/v1/safe_elec_devices",headers={**_db_headers(),"Prefer":"return=minimal"},
                      params={"device_id":f"eq.{key}"},json={"is_online":online_now,"updated_at":_now_bangkok().isoformat()},timeout=min(timeout, 5)).raise_for_status()
                except Exception as exc:
                    print(f"[SAFE_ELEC] online-state persistence failed: {type(exc).__name__}")
        _safe_elec_registry_last_sync=time.time()
        print(f"[SAFE_ELEC] registry synced: {len(rows)} device(s)")
    except Exception as exc: print(f"[SAFE_ELEC] registry sync failed: {type(exc).__name__}")

def persist_safe_elec_telemetry(device_key,payload,observed_at):
    if not _db_enabled(): return None
    project_id=_safe_elec_project_id()
    if not project_id or not _safe_elec_device_record(device_key):
        print(f"[SAFE_ELEC] telemetry rejected: device credential not registered ({device_key})"); return False
    timestamp=observed_at.astimezone(BANGKOK_TZ).isoformat()
    try:
        res=requests.post(f"{SUPABASE_URL}/rest/v1/safe_elec_telemetry",headers={**_db_headers(),"Prefer":"return=minimal"},
          json={"project_id":project_id,"device_id":device_key,"observed_at":timestamp,"payload":payload,
                "quality":{"transport":"https","auth":"device_token"}},timeout=8)
        res.raise_for_status()
        res=requests.patch(f"{SUPABASE_URL}/rest/v1/safe_elec_devices",headers={**_db_headers(),"Prefer":"return=minimal"},
          params={"device_id":f"eq.{device_key}"},
          json={"is_online":True,"last_seen":timestamp,"last_payload":payload,"updated_at":timestamp},timeout=8)
        res.raise_for_status(); return True
    except Exception as exc:
        print(f"[SAFE_ELEC] telemetry persistence failed: {type(exc).__name__}"); return False

def _latest_safe_elec_telemetry(device_key, timeout=8):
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
        timeout=timeout,
    )
    response.raise_for_status()
    rows = response.json()
    return rows[0] if rows else None


def _is_finite_measurement(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


_DASHBOARD_MEASUREMENT_FIELDS = (
    "current_temp", "humidity", "v_l1_l2", "v_l2_l3", "v_l3_l1",
    "a_l1", "a_l2", "a_l3", "a_n", "power_kw",
    "z1_v", "z1_a", "z1_w", "z2_v", "z2_a", "z2_w",
    "z3_v", "z3_a", "z3_w", "z4_v", "z4_a", "z4_w",
    "z5_v", "z5_a", "z5_w", "z6_v", "z6_a", "z6_w",
    "z_total_a", "gnd_resistance_ohm", "gnd_voltage_v",
)
_DASHBOARD_MEASUREMENT_FLAGS = ("balance_3ph_ok", "z_balance_ok", "gnd_system_ok")
_DASHBOARD_SENSOR_KEYS = (
    "temp", "humidity", "v_l1_l2", "v_l2_l3", "v_l3_l1",
    "a_l1", "a_l2", "a_l3", "z1_v", "z1_a", "z2_v", "z2_a", "z3_v", "z3_a",
    "gnd_resist", "gnd_volt", "sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground",
)


def _clear_dashboard_sensor_values(device, label="ไม่มีข้อมูล"):
    """Clear measurements and quality flags when no current value is available."""
    for field in _DASHBOARD_MEASUREMENT_FIELDS:
        if field in device:
            device[field] = None
    for field in _DASHBOARD_MEASUREMENT_FLAGS:
        if field in device:
            device[field] = None
    sensors = device.get("sensors") or {}
    for sensor_key in _DASHBOARD_SENSOR_KEYS:
        sensor = sensors.get(sensor_key)
        if isinstance(sensor, dict):
            sensor["value"] = label
            sensor["ok"] = None


def _clear_relay_telemetry(device):
    """Mark relay readback unknown when no fresh board telemetry is available."""
    device["relay_state"] = {f"z{i}": None for i in range(1, 7)}
    device["relay_gpio_levels"] = {f"z{i}": None for i in range(1, 7)}


def _apply_relay_telemetry(device, payload):
    """Map each firmware zone's state and GPIO readback to the same zone only."""
    states = dict(device.get("relay_state") or {})
    gpio_levels = dict(device.get("relay_gpio_levels") or {})
    for i in range(1, 7):
        zone = f"z{i}"
        state_key = f"z_state_{i}"
        if state_key in payload:
            raw_state = payload[state_key]
            if isinstance(raw_state, bool):
                states[zone] = raw_state
            elif type(raw_state) is int and raw_state in (0, 1):
                states[zone] = bool(raw_state)
        gpio_key = f"z_gpio_level_{i}"
        if gpio_key in payload:
            raw_gpio = payload[gpio_key]
            if isinstance(raw_gpio, str) and raw_gpio.strip().upper() in ("HIGH", "LOW"):
                gpio_levels[zone] = raw_gpio.strip().upper()
    device["relay_state"] = states
    device["relay_gpio_levels"] = gpio_levels


def _apply_dashboard_telemetry(device, row):
    """Overlay one authoritative DB snapshot; omitted fields remain UNKNOWN."""
    if not row:
        device["telemetry_status"] = "no_data"
        device["telemetry_received_at"] = None
        device["telemetry_age_seconds"] = None
        device["telemetry_stale"] = True
        device["is_online"] = False
        device["status_summary"] = "offline"
        device["last_seen"] = None
        device["last_updated"] = "-"
        device["telemetry_payload"] = {}
        _clear_dashboard_sensor_values(device, "ยังไม่มีข้อมูล")
        _clear_relay_telemetry(device)
        return

    _clear_dashboard_sensor_values(device, "รอข้อมูล")
    payload = row.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    # Retain the latest device telemetry for dashboard search and detail view.
    device["telemetry_payload"] = copy.deepcopy(payload)
    _apply_relay_telemetry(device, payload)
    for key, value in payload.items():
        normalized_key = FIELD_MAP.get(str(key).lower().strip(), str(key).lower().strip())
        if normalized_key in device and normalized_key not in ("sensors", "fault_list", "relay_state", "relay_gpio_levels"):
            device[normalized_key] = value
    for sensor_key in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
        if sensor_key not in payload:
            continue
        value = payload[sensor_key]
        if isinstance(value, bool):
            device["sensors"][sensor_key]["value"] = value
        elif _is_finite_measurement(value):
            device["sensors"][sensor_key]["value"] = value
        elif value is None or value == "":
            device["sensors"][sensor_key]["value"] = "รอข้อมูล"
        else:
            try:
                numeric_value = float(str(value).strip())
                device["sensors"][sensor_key]["value"] = numeric_value if math.isfinite(numeric_value) else value
            except (TypeError, ValueError):
                device["sensors"][sensor_key]["value"] = value

    received_at = row.get("received_at")
    device["telemetry_received_at"] = received_at
    try:
        received_dt = datetime.fromisoformat(str(received_at).replace("Z", "+00:00"))
        if received_dt.tzinfo is None:
            received_dt = received_dt.replace(tzinfo=BANGKOK_TZ)
        age = max(0.0, (_now_bangkok() - received_dt.astimezone(BANGKOK_TZ)).total_seconds())
        device["telemetry_age_seconds"] = round(age, 1)
        device["telemetry_stale"] = age >= CONFIG["STANDARD"]["OFFLINE_SEC"]
        device["telemetry_status"] = "stale" if device["telemetry_stale"] else "live"
        # Store timezone-aware Bangkok timestamps so freshness checks compare one shared clock.
        local_seen = received_dt.astimezone(BANGKOK_TZ)
        device["last_seen"] = local_seen
        device["last_updated"] = local_seen.strftime("%H:%M:%S")
        device["is_online"] = not device["telemetry_stale"]
        if device["telemetry_stale"]:
            _clear_relay_telemetry(device)
            device["status_summary"] = "offline"
            _clear_dashboard_sensor_values(device, "ข้อมูลหมดอายุ")
    except (TypeError, ValueError):
        _clear_relay_telemetry(device)
        device["last_seen"] = None
        device["last_updated"] = "-"
        device["telemetry_age_seconds"] = None
        device["telemetry_stale"] = True
        device["telemetry_status"] = "unavailable"
        device["is_online"] = False
        _clear_dashboard_sensor_values(device, "ไม่สามารถยืนยันข้อมูล")

def device_api_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):

        data = request.get_json(silent=True) or {}

        device_id = (
            request.args.get("device_id")
            or data.get("device_id")
        )

        token = request.headers.get("X-Device-Token", "")

        if not device_id or not token:
            return jsonify({"ok": False, "error": "UNKNOWN_DEVICE"}), 401

        if not _safe_elec_token_valid(device_id, token):
            return jsonify({"ok": False, "error": "INVALID_DEVICE_TOKEN"}), 401

        return fn(*args, **kwargs)

    return wrapper

app = Flask(__name__)

@app.after_request
def enforce_utf8_html(response):
    if response.mimetype == "text/html":
        response.headers["Content-Type"] = "text/html; charset=utf-8"
    # Observe standard MASTER OTA requests only; never log headers, tokens,
    # authorization values, request bodies, or query strings.
    ota_path = request.path.startswith("/api/jarvis/v1/firmware/") and not request.path.startswith("/api/jarvis/v1/firmware/backup/")
    if ota_path:
        device_id = (request.args.get("device_id") or "").strip()
        if not device_id:
            payload = request.get_json(silent=True)
            if isinstance(payload, dict):
                device_id = str(payload.get("device_id") or "").strip()
        if device_id == "SAFE-001":
            print(
                "[SAFE_ELEC_OTA] direction=device_request"
                f" device_id={device_id} method={request.method}"
                f" path={request.path} http_status={response.status_code}"
            )
    return response
app.secret_key = os.environ.get("SECRET_KEY", "SAFE-ELEC-2026-SECRET-KEY-CHANGE-ME-PLEASE")
CORS(app, supports_credentials=True)

from service_center import service_center_bp
app.register_blueprint(service_center_bp)

USER_DB = {
    "admin": {"password": "123456", "name": "ผู้ดูแลระบบ", "customer_id": "ALL"},
    "cust0891": {"password": "123456", "name": "อาคารหลัก ขอนแก่น", "customer_id": "CUST-0891"},
    "cust0002": {"password": "123456", "name": "สาขาเชียงใหม่", "customer_id": "CUST-0002"},
    "cust0004": {"password": "123456", "name": "โรงงานผลิต ระยอง", "customer_id": "CUST-0004"},
}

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
        "LINE_TOKEN": os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", os.environ.get("LINE_TOKEN", "")),
        "LINE_TO": os.environ.get("LINE_TO", os.environ.get("LINE_USER_ID", os.environ.get("LINE_GROUP_ID", ""))),
        "EMAIL_TO": os.environ.get("EMAIL_TO", ""),
        "EMAIL_FROM": os.environ.get("EMAIL_FROM", ""),
        "SMTP_SERVER": os.environ.get("SMTP_SERVER", "smtp.gmail.com"),
        "SMTP_PORT": int(os.environ.get("SMTP_PORT", "587")),
        "SMTP_USE_TLS": os.environ.get("SMTP_USE_TLS", "true").strip().lower() in ("1", "true", "yes", "on"),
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
    "in_control": "in_control", "safety_latched": "safety_lock",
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

DEVICE_LIST = [
    ("SAFE-001", "แผงหลัก+ย่อย อาคารหลัก", "CUST-0891", "ขอนแก่น", "office"),
    ("SAFE-001-BAK", "สำรอง — แผงหลัก อาคารหลัก", "CUST-0891", "ขอนแก่น", "office"),
]

TEMPLATE = {
    "device_id": "", "site_name": "", "customer_id": "",
    "province": "", "site_type": "",
    "last_updated": "-", "last_seen": None, "telemetry_payload": {},
    "ip_address": "", "firmware_version": "", "connection_type": "",
    "is_online": False, "status_summary": "offline",
    "last_alert_sent": None,
    "role": "UNKNOWN", "is_master": False,
    "backup_active": False, "in_control": False, "partner_online": None, "partner_id": "",
    "current_temp": None, "humidity": None, "power_status": "MAIN AC",
    "wiring_fault": False, "critical_shutdown": False,
    "relay_state": {"z1": None, "z2": None, "z3": None, "z4": None, "z5": None, "z6": None},
    "relay_gpio_levels": {"z1": None, "z2": None, "z3": None, "z4": None, "z5": None, "z6": None}, "safety_lock": False,
    "v_l1_l2": None, "v_l2_l3": None, "v_l3_l1": None,
    "a_l1": None, "a_l2": None, "a_l3": None, "a_n": None,
    "power_kw": None, "balance_3ph_ok": None,
    "z1_v": None, "z1_a": None, "z1_w": None,
    "z2_v": None, "z2_a": None, "z2_w": None,
    "z3_v": None, "z3_a": None, "z3_w": None,
    "z4_v": None, "z4_a": None, "z4_w": None,
    "z5_v": None, "z5_a": None, "z5_w": None,
    "z6_v": None, "z6_a": None, "z6_w": None,
    "z_total_a": None, "z_balance_ok": None,
    "gnd_resistance_ohm": None, "gnd_voltage_v": None, "gnd_system_ok": None,
    "sensors": {
        "temp": {"name": "อุณหภูมิตู้", "value": None, "ok": None},
        "humidity": {"name": "ความชื้น", "value": None, "ok": None},
        "comm": {"name": "สื่อสาร", "value": "ไม่เชื่อมต่อ", "ok": None},
        "psu": {"name": "แหล่งจ่ายภายใน", "value": "ตรวจสอบ", "ok": None},
        "esp": {"name": "อุปกรณ์ ESP", "value": "ไม่เชื่อมต่อ", "ok": None},
        "v_l1_l2": {"name": "แรงดัน L1-L2", "value": None, "ok": None},
        "v_l2_l3": {"name": "แรงดัน L2-L3", "value": None, "ok": None},
        "v_l3_l1": {"name": "แรงดัน L3-L1", "value": None, "ok": None},
        "a_l1": {"name": "กระแสเฟส 1", "value": None, "ok": None},
        "a_l2": {"name": "กระแสเฟส 2", "value": None, "ok": None},
        "a_l3": {"name": "กระแสเฟส 3", "value": None, "ok": None},
        "z1_v": {"name": "โซน1 แรงดัน", "value": None, "ok": None},
        "z1_a": {"name": "โซน1 กระแส", "value": None, "ok": None},
        "z2_v": {"name": "โซน2 แรงดัน", "value": None, "ok": None},
        "z2_a": {"name": "โซน2 กระแส", "value": None, "ok": None},
        "z3_v": {"name": "โซน3 แรงดัน", "value": None, "ok": None},
        "z3_a": {"name": "โซน3 กระแส", "value": None, "ok": None},
        "gnd_resist": {"name": "กราวด์-ความต้านทาน", "value": None, "unit": "Ω", "ok": None},
        "gnd_volt": {"name": "กราวด์-แรงดันรั่ว", "value": None, "unit": "V", "ok": None},
        "dualmode": {"name": "ระบบคู่ขนาน", "value": "รอข้อมูล", "ok": None},
        "sens_current": {"name": "เซ็นเซอร์กระแส", "value": "รอข้อมูล", "ok": None},
        "sens_temp": {"name": "เซ็นเซอร์อุณหภูมิ", "value": "รอข้อมูล", "unit": "°C", "ok": None},
        "sens_volt": {"name": "เซ็นเซอร์แรงดัน", "value": "รอข้อมูล", "ok": None},
        "sens_heat": {"name": "แรงดันไฟ (ค่ากำหนด)", "value": 320, "unit": "V", "ok": None},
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
devices = []
for dev_id, site, cust, prov, stype in DEVICE_LIST:
    d = copy.deepcopy(TEMPLATE)
    d["device_id"] = dev_id
    d["site_name"] = site
    d["customer_id"] = cust
    d["province"] = prov
    d["site_type"] = stype
    d["last_updated"] = "-"
    d["last_seen"] = None
    d["is_online"] = False
    d["sensors"]["esp"].update({"value": "ไม่เชื่อมต่อ", "ok": None})
    d["sensors"]["comm"].update({"value": "ไม่เชื่อมต่อ", "ok": None})
    devices.append(d)

def send_line_alert(message):
    """Send through LINE Messaging API (LINE Notify was discontinued in 2025)."""
    cfg = CONFIG["ALERT"]
    token = cfg.get("LINE_TOKEN", "")
    recipient = cfg.get("LINE_TO", "")
    if not token or not recipient or not cfg["ENABLED"]:
        print("[LINE] Messaging API ยังไม่พร้อม: ต้องมี channel access token และ LINE user/group ID")
        return False
    try:
        response = requests.post(
            "https://api.line.me/v2/bot/message/push",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"to": recipient, "messages": [{"type": "text", "text": str(message)[:4500]}]},
            timeout=8,
        )
        if response.status_code == 200:
            print("[LINE] Messaging API ส่งสำเร็จ")
            return True
        print(f"[LINE] Messaging API ส่งไม่สำเร็จ: HTTP {response.status_code}")
        return False
    except Exception as exc:
        print(f"[LINE] Messaging API ผิดพลาด: {type(exc).__name__}")
        return False


def _gmail_oauth_value(*names):
    """Read the first configured Gmail OAuth variable without exposing its value."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def send_email_alert(subject, body, to_email=None, attach_file=None):
    """Send mail through Gmail API over HTTPS; SMTP is deliberately not used on Render Free."""
    cfg = CONFIG["ALERT"]
    recipient = to_email or cfg["EMAIL_TO"]
    sender = cfg["EMAIL_FROM"] or _gmail_oauth_value("GMAIL_SENDER", "GOOGLE_EMAIL")
    client_id = _gmail_oauth_value(
        "GOOGLE_CLIENT_ID", "GMAIL_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_ID",
        "GMAIL_OAUTH_CLIENT_ID"
    )
    client_secret = _gmail_oauth_value(
        "GOOGLE_CLIENT_SECRET", "GMAIL_CLIENT_SECRET", "GOOGLE_OAUTH_CLIENT_SECRET",
        "GMAIL_OAUTH_CLIENT_SECRET"
    )
    refresh_token = _gmail_oauth_value(
        "GOOGLE_REFRESH_TOKEN", "GMAIL_REFRESH_TOKEN", "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GMAIL_OAUTH_REFRESH_TOKEN"
    )
    if not recipient:
        print("[Gmail API] ส่งไม่ได้: ไม่พบผู้รับ EMAIL_TO")
        return False
    if not client_id or not client_secret or not refresh_token:
        print("[Gmail API] ส่งไม่ได้: OAuth credentials are not visible to this service")
        return False
    if not sender:
        print("[Gmail API] ส่งไม่ได้: ไม่พบ EMAIL_FROM")
        return False

    try:
        token_response = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=15,
        )
        if not token_response.ok:
            print(f"[Gmail API] OAuth refresh failed: HTTP {token_response.status_code}")
            return False
        access_token = token_response.json().get("access_token")
        if not access_token:
            print("[Gmail API] OAuth refresh failed: access token missing")
            return False

        msg = MIMEMultipart()
        msg["From"] = sender
        msg["To"] = recipient
        msg["Subject"] = f"SAFE-ELEC: {subject}"
        msg.attach(MIMEText(body, "plain", "utf-8"))
        if attach_file:
            from email.mime.base import MIMEBase
            from email import encoders
            part = MIMEBase("application", "octet-stream")
            part.set_payload(attach_file["data"])
            encoders.encode_base64(part)
            part.add_header(
                "Content-Disposition",
                f'attachment; filename="{attach_file["name"]}"'
            )
            msg.attach(part)

        import base64
        raw_message = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        send_response = requests.post(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"raw": raw_message},
            timeout=20,
        )
        if not send_response.ok:
            print(f"[Gmail API] ส่งไม่สำเร็จ: HTTP {send_response.status_code}")
            return False
        message_id = send_response.json().get("id", "")
        print(f"[Gmail API] ส่งสำเร็จถึง {recipient}; message_id={message_id}")
        return True
    except requests.RequestException as exc:
        print(f"[Gmail API] เครือข่ายผิดพลาด: {type(exc).__name__}")
        return False
    except Exception as exc:
        print(f"[Gmail API] ส่งไม่สำเร็จ: {type(exc).__name__}")
        return False

def should_send_alert(dev):
    if not CONFIG["ALERT"]["ENABLED"]:
        return False
    if dev["alert_level"] == "normal":
        return False
    if not dev["last_alert_sent"]:
        return True
    delay = CONFIG["ALERT"]["SEND_REPEAT_DELAY_MIN"] * 60
    elapsed = (_now_bangkok() - dev["last_alert_sent"]).total_seconds()
    return elapsed > delay

def build_alert_message(dev):
    status_text = {
        "offline": "⚠️ ขาดการติดต่อ",
        "warning": "⚠️ มีสิ่งต้องเฝ้าระวัง",
        "critical": "🔴 ปัญหาร้ายแรง"
    }.get(dev["alert_level"], "แจ้งเตือน")
    backup_note = ""
    partner_online = dev.get("partner_online")
    if dev.get("backup_active"):
        backup_note = "\n🛡️ ระบบสำรองกำลังทำงานแทน"
    elif partner_online is False:
        backup_note = "\n⚠️ ไม่พบคู่ขนาน — ตรวจสอบการเชื่อมต่อ"
    elif partner_online is None:
        backup_note = "\n⏳ ยังไม่มีข้อมูลสถานะตัวสำรอง"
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

def _send_alert_channels(dev, subject, message):
    try:
        # LINE is intentionally dormant until its Messaging API credentials and
        # recipient are configured and verified. Do not call it on every alert.
        email_ok = send_email_alert(subject, message)
        if email_ok:
            dev["last_alert_sent"] = _now_bangkok()
            print(f"[ALERT] Gmail ส่งสำเร็จ: DEVICE={dev['device_id']}")
        else:
            print(f"[ALERT] Gmail ยังส่งไม่สำเร็จ: DEVICE={dev['device_id']}")
    finally:
        dev["_alert_sending"] = False


def trigger_alert(dev):
    if not should_send_alert(dev) or dev.get("_alert_sending"):
        return
    status_text = {
        "offline": "ขาดการติดต่อ",
        "warning": "เฝ้าระวัง",
        "critical": "แจ้งเตือนรุนแรง"
    }.get(dev["alert_level"], "แจ้งเตือน")
    message = build_alert_message(dev)
    subject = f"{dev['device_id']} — {status_text}"
    dev["_alert_sending"] = True
    try:
        threading.Thread(
            target=_send_alert_channels,
            args=(dev, subject, message),
            name=f"safeelec-alert-{dev['device_id']}",
            daemon=False,
        ).start()
    except Exception:
        dev["_alert_sending"] = False
        raise


def generate_excel_report():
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
    
    for row, d in enumerate(devices, start=1):
        status_fmt = fmt_green if d["alert_level"]=="normal" else fmt_yellow if d["alert_level"]=="warning" else fmt_red
        online_fmt = fmt_online if d["is_online"] else fmt_offline
        role_label = d.get("role", "-")
        if d.get("backup_active"):
            role_label += " (ทำงานแทน)"
        
        ws1.write(row, 0, _now_bangkok().strftime("%d/%m/%Y"), fmt_center)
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
    
    for row, d in enumerate(devices, start=1):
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
        ws2.write(row, 15, "⏳ รอข้อมูล" if d.get("balance_3ph_ok") is None else "✅ ปกติ" if d.get("balance_3ph_ok") else "⚠️ ไม่สมดุล", fmt_center)
        ws2.write(row, 16, "⏳ รอข้อมูล" if d.get("z_balance_ok") is None else "✅ ปกติ" if d.get("z_balance_ok") else "⚠️ ไม่สมดุล", fmt_center)
        ws2.write(row, 17, d.get("power_status", "-"), fmt_center)
        ws2.write(row, 18, "ON" if any(v is True for v in (d.get("relay_state") or {}).values()) else "OFF/UNKNOWN", fmt_center)
        ws2.write(row, 19, "ล็อก" if d.get("safety_lock") else "ปกติ", fmt_center)

    # ===== แผ่น 3: สถานะเซ็นเซอร์ =====
    ws3 = workbook.add_worksheet("สถานะเซ็นเซอร์")
    headers_sensor = ["รหัสอุปกรณ์", "ชื่อสถานที่", "เซ็นเซอร์", "ค่าที่วัดได้", "สถานะ"]
    for col, h in enumerate(headers_sensor):
        ws3.write(0, col, h, fmt_header)
        ws3.set_column(col, col, 22)
    
    row_num = 1
    for d in devices:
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
        "name": f"SAFE-ELEC-Report-{_now_bangkok().strftime('%Y%m%d-%H%M%S')}.xlsx"
    }

def check_ground(dev):
    S = CONFIG["STANDARD"]
    faults = []
    gr = dev.get("gnd_resistance_ohm")
    gv = dev.get("gnd_voltage_v")
    gr_valid = _is_finite_measurement(gr) and gr > 0
    gv_valid = _is_finite_measurement(gv) and gv > 0

    if not gr_valid:
        dev["sensors"]["gnd_resist"]["value"] = "รอข้อมูล"
        dev["sensors"]["gnd_resist"]["ok"] = None
    else:
        dev["sensors"]["gnd_resist"]["value"] = gr
        if gr > S["GND_RES_WARN"]:
            dev["sensors"]["gnd_resist"]["ok"] = False
            faults.append(f"🔴 กราวด์ไม่ดี! {gr}Ω (มาตรฐาน ≤ {S['GND_RES_OK']}Ω)")
        elif gr > S["GND_RES_OK"]:
            dev["sensors"]["gnd_resist"]["ok"] = False
            faults.append(f"⚠️ กราวด์ควรปรับปรุง: {gr}Ω")
        else:
            dev["sensors"]["gnd_resist"]["ok"] = True

    if not gv_valid:
        dev["sensors"]["gnd_volt"]["value"] = "รอข้อมูล"
        dev["sensors"]["gnd_volt"]["ok"] = None
    else:
        dev["sensors"]["gnd_volt"]["value"] = gv
        if gv > S["GND_V_OK"]:
            dev["sensors"]["gnd_volt"]["ok"] = False
            faults.append(f"🔴 แรงดันรั่วสูง: {gv}V (ปกติ ≤ {S['GND_V_OK']}V)")
        else:
            dev["sensors"]["gnd_volt"]["ok"] = True

    dev["gnd_system_ok"] = bool(gr <= S["GND_RES_OK"] and gv <= S["GND_V_OK"]) if gr_valid and gv_valid else None
    return faults

def check_balance(i1, i2, i3):
    if not all(_is_finite_measurement(value) for value in (i1, i2, i3)):
        return None
    total = i1 + i2 + i3
    if total <= 0: return True
    avg = total / 3
    for value in (i1, i2, i3):
        if abs(value - avg) > CONFIG["STANDARD"]["BALANCE_MAX_A"]: return False
        if avg > 0 and abs(value - avg) / avg * 100 > CONFIG["STANDARD"]["BALANCE_MAX_PCT"]: return False
    return True

def check_dual_backup(dev):
    faults = []
    role = dev.get("role", "UNKNOWN")
    is_active = dev.get("backup_active", False)
    partner_online = dev.get("partner_online")
    if role == "MASTER":
        if partner_online is True:
            dev["sensors"]["dualmode"]["value"] = "ตัวหลัก — พบตัวสำรอง"
            dev["sensors"]["dualmode"]["ok"] = True
        elif partner_online is False:
            dev["sensors"]["dualmode"]["value"] = "ตัวหลัก — ไม่พบตัวสำรอง"
            dev["sensors"]["dualmode"]["ok"] = False
            faults.append("⚠️ ไม่พบตัวสำรอง — ตรวจสอบการเชื่อมต่อ")
        else:
            dev["sensors"]["dualmode"]["value"] = "รอข้อมูลสถานะตัวสำรอง"
            dev["sensors"]["dualmode"]["ok"] = None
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
    required_values = (dev.get("z1_v"), dev.get("z1_a"), dev.get("z2_v"), dev.get("z2_a"), dev.get("z3_v"), dev.get("z3_a"))
    if not all(_is_finite_measurement(value) for value in required_values):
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
    S = CONFIG["STANDARD"]
    faults = check_ground(dev)
    faults += check_dual_backup(dev)
    update_device_energy(dev)

    sensors_list = [
        ("sens_current", "เซ็นเซอร์กระแส"), ("sens_temp", "เซ็นเซอร์อุณหภูมิ"),
        ("sens_volt", "เซ็นเซอร์แรงดัน"), ("sens_heat", "แรงดันไฟ (ค่ากำหนด)"),
        ("sens_ground", "เซ็นเซอร์กราวด์"),
    ]
    for key, name in sensors_list:
        val = dev["sensors"][key]["value"]
        if _is_finite_measurement(val):
            dev["sensors"][key]["ok"] = True
        elif val == "ปกติ" or val is True:
            dev["sensors"][key]["ok"] = True
            dev["sensors"][key]["value"] = "ปกติ"
        elif val in ("เสีย", "ผิดปกติ", False):
            dev["sensors"][key]["ok"] = False
            dev["sensors"][key]["value"] = "เสีย"
            faults.append(f"❌ {name} ทำงานผิดปกติ")
        elif val in (None, ""):
            dev["sensors"][key]["ok"] = None
            dev["sensors"][key]["value"] = "รอข้อมูล"
        else:
            dev["sensors"][key]["ok"] = None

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

    temperature = dev.get("current_temp")
    if not _is_finite_measurement(temperature):
        dev["sensors"]["temp"]["value"] = "รอข้อมูล"
        dev["sensors"]["temp"]["ok"] = None
    else:
        dev["sensors"]["temp"]["value"] = temperature
        if not dev["is_online"]:
            dev["sensors"]["temp"]["ok"] = None
        elif temperature < S["TEMP_MIN"] or temperature > S["TEMP_MAX"]:
            dev["sensors"]["temp"]["ok"] = False
            faults.append(f"❌ อุณหภูมิผิดปกติ: {temperature}°C")
        elif temperature >= S["TEMP_ALERT"]:
            dev["sensors"]["temp"]["ok"] = False
            faults.append(f"⚠️ อุณหภูมิสูง: {temperature}°C")
        else:
            dev["sensors"]["temp"]["ok"] = True

    humidity = dev.get("humidity")
    if not _is_finite_measurement(humidity):
        dev["sensors"]["humidity"]["value"] = "รอข้อมูล"
        dev["sensors"]["humidity"]["ok"] = None
    else:
        dev["sensors"]["humidity"]["value"] = humidity
        dev["sensors"]["humidity"]["ok"] = S["HUMI_MIN"] <= humidity <= S["HUMI_MAX"] if dev["is_online"] and humidity > 0 else None

    for key in ("v_l1_l2", "v_l2_l3", "v_l3_l1"):
        value = dev.get(key)
        if not _is_finite_measurement(value):
            dev["sensors"][key]["value"] = "รอข้อมูล"
            dev["sensors"][key]["ok"] = None
        else:
            dev["sensors"][key]["value"] = value
            dev["sensors"][key]["ok"] = S["V3_MIN"] <= value <= S["V3_MAX"] if dev["is_online"] else None

    for key in ("a_l1", "a_l2", "a_l3"):
        value = dev.get(key)
        if not _is_finite_measurement(value):
            dev["sensors"][key]["value"] = "รอข้อมูล"
            dev["sensors"][key]["ok"] = None
        else:
            dev["sensors"][key]["value"] = value
            dev["sensors"][key]["ok"] = None if not dev["is_online"] or value == 0 else True

    for key in ("z1_v", "z2_v", "z3_v"):
        value = dev.get(key)
        if not _is_finite_measurement(value):
            dev["sensors"][key]["value"] = "รอข้อมูล"
            dev["sensors"][key]["ok"] = None
        else:
            dev["sensors"][key]["value"] = value
            dev["sensors"][key]["ok"] = S["V1_MIN"] <= value <= S["V1_MAX"] if dev["is_online"] else None

    for key in ("z1_a", "z2_a", "z3_a"):
        value = dev.get(key)
        if not _is_finite_measurement(value):
            dev["sensors"][key]["value"] = "รอข้อมูล"
            dev["sensors"][key]["ok"] = None
        else:
            dev["sensors"][key]["value"] = value
            dev["sensors"][key]["ok"] = None if not dev["is_online"] or value == 0 else True

    phase_currents = (dev.get("a_l1"), dev.get("a_l2"), dev.get("a_l3"))
    dev["balance_3ph_ok"] = check_balance(*phase_currents)
    zone_currents = (dev.get("z1_a"), dev.get("z2_a"), dev.get("z3_a"))
    dev["z_total_a"] = round(sum(zone_currents), 2) if all(_is_finite_measurement(value) for value in zone_currents) else None
    dev["z_balance_ok"] = check_balance(*zone_currents)

    if dev["is_online"] and dev["balance_3ph_ok"] is False:
        faults.append("⚠️ ระบบ 380V ไม่สมดุล")
    if dev["is_online"] and dev["z_balance_ok"] is False and _is_finite_measurement(dev["z_total_a"]) and dev["z_total_a"] > 0:
        faults.append("⚠️ ระบบ 220V ไม่สมดุล")

    critical = any("🔴" in fault for fault in faults)
    warning = any("⚠️" in fault for fault in faults)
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

    # ESP32 ส่งข้อมูล POST โดยใช้ Device Token
    if request.path == "/api/data" and request.method == "POST":
        return

    # Legacy ESP32 polling remains compatible; ON commands are gated by the
    # device's reported control/safety state. Updated firmware uses token auth.
    if request.path in ["/api/config", "/api/command"] and request.method == "GET":
        return

    # ESP32 ขอคำสั่งผ่าน endpoint แบบ token-protected รุ่นใหม่
    if request.path == "/api/device/command" and request.method == "GET":
        return

    # JARVIS integration routes are authenticated by jarvis_api_required.
    if request.path in (
        "/api/jarvis/v1/health",
        "/api/jarvis/v1/auto-iot/health",
        "/api/jarvis/v1/device-credentials/sync",
    ):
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
    now = _now_bangkok()
    sync_safe_elec_device_registry()
    for d in devices:
        if d["last_seen"]:
            sec = (now - d["last_seen"]).total_seconds()
            d["is_online"] = sec < CONFIG["STANDARD"]["OFFLINE_SEC"]
        else:
            d["is_online"] = False
        check_all(d)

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


def validate_jarvis_credential_sync_payload(data):
    device_id = str((data or {}).get("device_id") or "").strip()
    token_hash = str((data or {}).get("token_hash") or "").strip().lower()
    previous_hash = (data or {}).get("previous_token_hash")
    is_active = (data or {}).get("is_active")
    if device_id not in ("SAFE-001", "SAFE-001-BAK"):
        return None, "INVALID_SAFE_ELEC_DEVICE"
    if not re.fullmatch(r"[0-9a-f]{64}", token_hash):
        return None, "INVALID_DEVICE_TOKEN_HASH"
    if previous_hash is not None:
        previous_hash = str(previous_hash).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", previous_hash):
            return None, "INVALID_PREVIOUS_DEVICE_TOKEN_HASH"
    if not isinstance(is_active, bool):
        return None, "INVALID_DEVICE_CREDENTIAL_STATUS"
    return {
        "device_id": device_id,
        "token_hash": token_hash,
        "previous_token_hash": previous_hash,
        "is_active": is_active,
    }, None


@app.route("/api/jarvis/v1/device-credentials/sync", methods=["POST"])
@jarvis_api_required
def jarvis_sync_device_credentials():
    payload, error = validate_jarvis_credential_sync_payload(request.get_json(silent=True) or {})
    if error:
        return jsonify({"ok": False, "error": error}), 400
    if not _db_enabled():
        return jsonify({"ok": False, "error": "SAFE_ELEC_DATABASE_NOT_CONFIGURED"}), 503
    if not _safe_elec_project_id():
        return jsonify({"ok": False, "error": "SAFE_ELEC_PROJECT_NOT_ACTIVE"}), 503

    expected_site_type = "main" if payload["device_id"] == "SAFE-001" else "backup"
    try:
        registry = requests.get(
            f"{SUPABASE_URL}/rest/v1/safe_elec_devices",
            headers=_db_headers(),
            params={"device_id": f"eq.{payload['device_id']}", "select": "device_id,site_type", "limit": "1"},
            timeout=8,
        )
        registry.raise_for_status()
        rows = registry.json()
        if not rows or rows[0].get("site_type") != expected_site_type:
            return jsonify({"ok": False, "error": "SAFE_ELEC_DEVICE_REGISTRY_MISMATCH"}), 409

        response = requests.post(
            f"{SUPABASE_URL}/rest/v1/safe_elec_device_credentials",
            headers={**_db_headers(), "Prefer": "resolution=merge-duplicates,return=representation"},
            params={"on_conflict": "device_id"},
            json={
                "device_id": payload["device_id"],
                "token_hash": payload["token_hash"],
                "previous_token_hash": payload["previous_token_hash"],
                "is_active": payload["is_active"],
                "updated_at": _now_bangkok().isoformat(),
            },
            timeout=8,
        )
        response.raise_for_status()
        updated = response.json()
        if not updated:
            return jsonify({"ok": False, "error": "SAFE_ELEC_DEVICE_CREDENTIAL_NOT_FOUND"}), 404
        return jsonify({
            "ok": True,
            "device_id": payload["device_id"],
            "credential_hash_synced": True,
            "credential_authority": "jarvis_vault",
        }), 200
    except requests.RequestException as exc:
        print(f"[SAFE_ELEC] JARVIS credential hash sync failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "SAFE_ELEC_CREDENTIAL_SYNC_FAILED"}), 503


@app.route("/api/jarvis/v1/health", methods=["GET"])
@jarvis_api_required
def jarvis_integration_health():
    project_id = _safe_elec_project_id() if _db_enabled() else None
    device_rows = []
    for dev in devices:
        device_rows.append({
            "device_id": dev.get("device_id"),
            "role": dev.get("role"),
            "is_online": bool(dev.get("is_online")),
            "status": dev.get("status_summary"),
            "alert_level": dev.get("alert_level"),
            "last_seen": dev["last_seen"].astimezone(BANGKOK_TZ).isoformat() if dev.get("last_seen") else None,
            "last_updated": dev.get("last_updated"),
            "backup_active": bool(dev.get("backup_active")),
            "partner_online": dev.get("partner_online"),
            "fault_list": list(dev.get("fault_list") or []),
            "current_temp": dev.get("current_temp"),
            "humidity": dev.get("humidity"),
            "v_l1_l2": dev.get("v_l1_l2"),
            "v_l2_l3": dev.get("v_l2_l3"),
            "v_l3_l1": dev.get("v_l3_l1"),
            "a_l1": dev.get("a_l1"),
            "a_l2": dev.get("a_l2"),
            "a_l3": dev.get("a_l3"),
            "power_kw": dev.get("power_kw"),
            "relay_state": dev.get("relay_state"),
            "safety_lock": dev.get("safety_lock"),
            "firmware_version": dev.get("firmware_version"),
        })
    return jsonify({
        "ok": True,
        "service": "SAFE-ELEC",
        "integration": "JARVIS CONNECTOR V1",
        "read_only": True,
        "server_time": _now_bangkok().isoformat(),
        "safe_elec_db_configured": _db_enabled(),
        "safe_elec_project_connected": bool(project_id),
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
            observed = observed.replace(tzinfo=BANGKOK_TZ)
        current = now or _now_bangkok()
        if current.tzinfo is None:
            current = current.astimezone(BANGKOK_TZ)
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


def _summarize_product_bindings(device_rows, required_products=("auto_iot_pro",)):
    """Validate this project's own product association; do not require cross-product enrollment."""
    required_products = tuple(required_products)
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

def _summarize_auto_iot_water_profile(metadata):
    """Validate an explicitly configured AUTO IoT water-meter profile; never invent calibration."""
    metadata = metadata if isinstance(metadata, dict) else {}
    profile_ids = metadata.get("sensor_profile_ids")
    profile_ids = profile_ids if isinstance(profile_ids, dict) else {}
    profile_id = str(profile_ids.get("auto_iot_pro") or "").strip()
    profiles = metadata.get("sensor_profiles")
    profiles = profiles if isinstance(profiles, dict) else {}
    profile = profiles.get("auto_iot_pro")
    profile = profile if isinstance(profile, dict) else {}
    if not profile_id or not profile:
        return {"status": "missing_or_unverified", "profile_id": profile_id or None,
                "sensor_type": None, "unit": None, "calibration_configured": False}
    configured_id = str(profile.get("profile_id") or "").strip()
    sensor_type = str(profile.get("sensor_type") or "").strip().lower()
    unit = str(profile.get("unit") or "").strip()
    try:
        liters_per_pulse = float(profile.get("liters_per_pulse"))
        calibration_valid = liters_per_pulse > 0 and liters_per_pulse < float("inf")
    except (TypeError, ValueError):
        calibration_valid = False
    ready = (configured_id == profile_id and sensor_type == "water_meter"
             and unit.lower() in {"l", "liter", "liters", "litre", "litres"}
             and calibration_valid)
    return {"status": "ready" if ready else "needs_configuration",
            "profile_id": profile_id, "sensor_type": sensor_type or None,
            "unit": unit or None, "calibration_configured": calibration_valid}


def load_auto_iot_core_snapshot():
    """Read the shared IoT Core project/device registry without SAFE-ELEC field mapping."""
    # AUTO IoT PRO must use its own project key. Never reuse SAFE-ELEC's
    # project or the legacy shared IOT_PROJECT_KEY.
    project_key = os.environ.get("AUTO_IOT_PROJECT_KEY", "").strip()
    if not _db_enabled() or not project_key:
        return {
            "configured": False, "connected": False,
            "reason": "IOT_CORE_ENVIRONMENT_NOT_CONFIGURED",
            "project_key": None, "project_status": None,
            "devices": [], "device_pair": {"status": "unconfigured"}
        }
    if project_key == SAFE_ELEC_PROJECT_KEY:
        return {
            "configured": True, "connected": False,
            "reason": "AUTO_IOT_PROJECT_SCOPE_CONFLICT",
            "project_key": project_key, "project_status": None,
            "devices": [], "device_pair": {"status": "unconfigured"},
            "product_bindings": {"status": "unavailable"},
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

        devices_response = requests.get(
            f"{SUPABASE_URL}/rest/v1/iot_core_devices",
            headers=_db_headers(),
            params={
                "project_id": f"eq.{iot_project['id']}",
                "select": "id,device_key,display_name,device_type,hardware_model,role,status,capabilities,metadata,last_seen_at,firmware_version",
                "order": "registered_at.asc",
                "limit": "100"
            },
            timeout=8
        )
        devices_response.raise_for_status()
        core_devices = devices_response.json()

        telemetry_response = requests.get(
            f"{SUPABASE_URL}/rest/v1/iot_core_telemetry",
            headers=_db_headers(),
            params={
                "project_id": f"eq.{iot_project['id']}",
                "select": "device_id,received_at",
                "order": "received_at.desc",
                "limit": "500"
            },
            timeout=8
        )
        telemetry_response.raise_for_status()
        telemetry_rows = telemetry_response.json()
        latest_received_by_device = {}
        for row in telemetry_rows:
            device_uuid = row.get("device_id")
            if device_uuid and device_uuid not in latest_received_by_device:
                latest_received_by_device[device_uuid] = row.get("received_at")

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
            auto_iot_sensor_profile = _summarize_auto_iot_water_profile(metadata)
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
                "last_seen_at": row.get("last_seen_at"),
                "last_telemetry_received_at": latest_received_by_device.get(row.get("id")),
                "hardware_connection_status": "live" if _iot_activity_is_live(latest_received_by_device.get(row.get("id"))) else "awaiting_hardware",
                "sensor_profile_references": sensor_profile_references,
                "sensor_profile_reference_present": any(sensor_profile_references.values()),
                "auto_iot_sensor_profile": auto_iot_sensor_profile,
                "product_systems": metadata.get("product_systems")
                    if isinstance(metadata.get("product_systems"), list) else [],
            })

        return {
            "configured": True, "connected": True,
            "project_key": project_key,
            "project_status": iot_project.get("status"),
            "devices": device_rows,
            "device_pair": _summarize_iot_core_device_pair(device_rows),
            "product_bindings": _summarize_product_bindings(
                device_rows, required_products=("auto_iot_pro",)
            ),
        }
    except Exception as exc:
        print(f"[AUTO_IOT] read-only Core lookup failed: {type(exc).__name__}")
        return {
            "configured": True, "connected": False,
            "reason": "IOT_CORE_READ_FAILED",
            "project_key": project_key, "project_status": None,
            "devices": [], "device_pair": {"status": "unavailable"}
        }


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
        "server_time": _now_bangkok().isoformat(),
        "iot_core_configured": snapshot.get("configured", False),
        "iot_project_connected": snapshot.get("connected", False),
        "iot_project_key": snapshot.get("project_key"),
        "iot_project_status": snapshot.get("project_status"),
        "iot_core_connection_error": snapshot.get("reason"),
        "registered_devices_loaded": len(device_rows),
        "device_pair": snapshot.get("device_pair", {"status": "unavailable"}),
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
        "registered_devices_loaded": len(devices),
    }), 200

@app.route("/")
def home():
    if "username" in session:
        return redirect("/dashboard")
    return redirect("/login")

@app.route("/api/config", methods=["GET"])
def get_device_config():
    dev_id = request.args.get("device_id", "").strip()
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
def get_data():
    dev_id = request.args.get("device_id", "SAFE-001")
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
    data = request.get_json(force=True) or {}
    now = _now_bangkok()
    normalized = {}
    for key, value in data.items():
        key_low = key.lower().strip()
        std_key = FIELD_MAP.get(key_low, key_low)
        normalized[std_key] = value
    dev_id = normalized.get("device_id", "")
    if not dev_id:
        return jsonify({"ok": False, "error": "ต้องระบุ device_id"}), 400
    d = next((dev for dev in devices if dev["device_id"] == dev_id), None)
    if not d:
        return jsonify({"ok": False, "error": f"ไม่พบอุปกรณ์: {dev_id}"}), 404
    # Each POST is a fresh snapshot: omitted values become UNKNOWN, not old readings.
    _clear_dashboard_sensor_values(d, "รอข้อมูล")
    _clear_relay_telemetry(d)
    for k, v in normalized.items():
        if k in d and k not in ["sensors", "fault_list", "relay_state", "relay_gpio_levels"]:
            d[k] = v
    _apply_relay_telemetry(d, normalized)
    # Copy sensor telemetry into the exact structure consumed by the dashboard
    # before check_all() evaluates sensor status.
    for sensor_key in ("sens_current", "sens_temp", "sens_volt", "sens_heat", "sens_ground"):
        if sensor_key not in normalized:
            continue
        sensor_value = normalized[sensor_key]
        if isinstance(sensor_value, bool):
            d["sensors"][sensor_key]["value"] = sensor_value
        elif isinstance(sensor_value, (int, float)):
            d["sensors"][sensor_key]["value"] = sensor_value
        elif sensor_value is None or sensor_value == "":
            d["sensors"][sensor_key]["value"] = "รอข้อมูล"
        else:
            # Firmware may encode numeric readings as JSON strings.
            try:
                numeric_value = float(str(sensor_value).strip())
                d["sensors"][sensor_key]["value"] = numeric_value
            except (TypeError, ValueError):
                d["sensors"][sensor_key]["value"] = sensor_value
    d["last_updated"] = now.strftime("%H:%M:%S")
    d["last_seen"] = now
    d["is_online"] = True
    d = check_all(d)
    persisted = persist_safe_elec_telemetry(dev_id, normalized, now)
    if persisted is False:
        return jsonify({"ok": False, "error": "SAFE_ELEC_PERSISTENCE_FAILED"}), 503
    if persisted is True:
        try:
            _acknowledge_safe_elec_relay_commands(
                dev_id, normalized, now.astimezone(BANGKOK_TZ)
            )
        except Exception as exc:
            # Telemetry remains accepted; the command stays pending until a later
            # board report can be checked again. Never infer acknowledgement.
            print(f"[SAFE_ELEC] relay command acknowledgement deferred: {type(exc).__name__}")
    return jsonify({
        "ok": True,
        "device_id": dev_id,
        "role": d["role"],
        "backup_active": d["backup_active"],
        "status": d["status_summary"],
        "received_fields": len(normalized)
    }), 200

@app.route("/api/devices")
def get_devices():
    # Match the dashboard's authentication boundary. An expired/missing session
    # must be explicit, never look like an empty device registry.
    if "username" not in session:
        return jsonify({"ok": False, "error": "AUTH_REQUIRED",
                        "message": "กรุณาเข้าสู่ระบบใหม่"}), 401

    # Backward compatibility: sessions created before customer scoping was
    # added may contain a username but no cust_id. Recover the same scope from
    # the existing account record; never widen a customer to ALL.
    username = str(session.get("username", "")).strip()
    my_cust = str(session.get("cust_id") or "").strip()
    if not my_cust:
        account = USER_DB.get(username, {})
        my_cust = str(account.get("customer_id") or "").strip()
        if my_cust:
            session["cust_id"] = my_cust
    if not my_cust:
        return jsonify({"ok": False, "error": "CUSTOMER_SCOPE_MISSING"}), 403

    # Refresh the existing SAFE-ELEC registry before applying tenant scope.
    # This does not create devices or change project/device ownership.
    try:
        sync_safe_elec_device_registry(timeout=2)
    except Exception as exc:
        print(f"[SAFE_ELEC] dashboard registry refresh failed: {type(exc).__name__}")

    if my_cust == "ALL":
        visible_devices = list(devices)
    else:
        visible_devices = [
            d for d in devices
            if str(d.get("customer_id", "")).strip() == my_cust
        ]
    # Attach durable desired state separately from board firmware/GPIO readback.
    # If storage cannot be read, show UNKNOWN instead of inventing OFF.
    for device in visible_devices:
        try:
            device["relay_command_state"] = _load_safe_elec_relay_command_state(device["device_id"])
        except Exception as exc:
            print(f"[SAFE_ELEC] relay command state unavailable: {type(exc).__name__}")
            device["relay_command_state"] = None
    # Restore the established full dashboard data contract. Device discovery remains
    # tenant-scoped by visible_devices before this response is built.
    response = jsonify(visible_devices)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response

@app.route("/api/report-excel")
def download_report():
    if "username" not in session:
        return redirect("/login")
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
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if username in USER_DB and USER_DB[username]["password"] == password:
        session["username"] = username
        session["cust_id"] = USER_DB[username]["customer_id"]
        session["name"] = USER_DB[username]["name"]
        return redirect("/dashboard")
    return redirect("/login?err=ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.route("/api/zone-labels", methods=["GET", "POST"])
def zone_labels_api():
    if "username" not in session:
        return jsonify({"ok": False, "error": "AUTH_REQUIRED"}), 401
    username = str(session.get("username", "")).strip()
    customer_scope = str(session.get("cust_id") or USER_DB.get(username, {}).get("customer_id") or "").strip()
    data = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
    requested_customer_id = str((data.get("customer_id") if request.method == "POST" else request.args.get("customer_id")) or "").strip()
    # Regular customers operate only on their session-bound customer scope; do not
    # require exposing that identifier in the rendered dashboard DOM.
    if customer_scope == "ALL":
        customer_id = requested_customer_id
        if not customer_id:
            return jsonify({"ok": False, "error": "CUSTOMER_ID_REQUIRED"}), 400
    else:
        if not customer_scope:
            return jsonify({"ok": False, "error": "CUSTOMER_SCOPE_REQUIRED"}), 403
        if requested_customer_id and requested_customer_id != customer_scope:
            return jsonify({"ok": False, "error": "DEVICE_OUTSIDE_CUSTOMER_SCOPE"}), 403
        customer_id = customer_scope
    if not _db_enabled():
        return jsonify({"ok": False, "error": "ZONE_LABEL_STORAGE_UNAVAILABLE"}), 503
    endpoint = f"{SUPABASE_URL}/rest/v1/safe_elec_zone_labels"
    if request.method == "GET":
        try:
            response = requests.get(endpoint, headers=_db_headers(),
                params={"customer_id": f"eq.{customer_id}", "select": "zone,label", "order": "zone.asc"}, timeout=8)
            response.raise_for_status()
            return jsonify({"ok": True, "customer_id": customer_id,
                "labels": {row["zone"]: row["label"] for row in response.json()}})
        except Exception as exc:
            print(f"[SAFE_ELEC] zone-label read failed: {type(exc).__name__}")
            return jsonify({"ok": False, "error": "ZONE_LABEL_READ_FAILED"}), 503
    zone = str(data.get("zone", "")).strip().lower()
    label = str(data.get("label", "")).strip()
    if zone not in {f"z{i}" for i in range(1, 7)}:
        return jsonify({"ok": False, "error": "INVALID_ZONE"}), 400
    if not label or len(label) > 80:
        return jsonify({"ok": False, "error": "LABEL_MUST_BE_1_TO_80_CHARACTERS"}), 400
    try:
        response = requests.post(endpoint, params={"on_conflict": "customer_id,zone"},
            headers={**_db_headers(), "Prefer": "resolution=merge-duplicates,return=representation"},
            json={"customer_id": customer_id, "zone": zone, "label": label,
                  "updated_by": username, "updated_at": _now_bangkok().isoformat()}, timeout=8)
        response.raise_for_status()
        return jsonify({"ok": True, "customer_id": customer_id, "zone": zone, "label": label})
    except Exception as exc:
        print(f"[SAFE_ELEC] zone-label save failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "ZONE_LABEL_SAVE_FAILED"}), 503


@app.route("/dashboard")
def dashboard():
    if "username" not in session:
        return redirect("/login")
    # Rehydrate the server-rendered first paint from the existing SAFE-ELEC registry.
    # This keeps the dashboard useful even before client-side API rendering completes.
    try:
        sync_safe_elec_device_registry(timeout=2)
    except Exception as exc:
        print(f"[SAFE_ELEC] initial dashboard registry refresh failed: {type(exc).__name__}")
    username = str(session.get("username", "")).strip()
    customer_scope = str(session.get("cust_id") or USER_DB.get(username, {}).get("customer_id") or "").strip()
    if customer_scope == "ALL":
        initial_devices = list(devices)
    elif customer_scope:
        initial_devices = [
            device for device in devices
            if str(device.get("customer_id", "")).strip() == customer_scope
        ]
    else:
        initial_devices = []
    is_admin = customer_scope == "ALL"
    return render_template_string("""
<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SAFE-ELEC PLATFORM</title>
<style>
*{margin:0;padding:0;box-sizing:border-box;font-family:"Noto Sans Thai","Leelawadee UI",Tahoma,sans-serif}
body{background:#0f1629;color:#fff;padding:16px;line-height:1.5}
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
.relay-actions{display:flex;gap:8px;margin-top:8px}.relay-btn{flex:1;min-height:40px;border:0;border-radius:8px;font-weight:800;font-size:14px;cursor:pointer;color:#fff}.relay-btn.on{background:#16a34a;box-shadow:inset 0 0 0 1px #4ade80}.relay-btn.off{background:#dc2626;box-shadow:inset 0 0 0 1px #f87171}.relay-btn:disabled{opacity:.55;cursor:wait}.relay-status{font-size:12px;margin-top:6px;color:#cbd5e1}.zone-label-input{display:block;width:100%;margin:7px 0;padding:8px;border:1px solid #52678e;border-radius:6px;background:#101a31;color:#fff}.save-zone-label{padding:7px 10px;border:0;border-radius:6px;background:#2f9;color:#032;font-weight:700;cursor:pointer}.save-zone-label:disabled{opacity:.6}.btn-report{display:inline-block;margin-left:10px;padding:6px 12px;background:#2f9;color:#032;border-radius:6px;text-decoration:none;font-weight:bold;font-size:13px}
</style>
</head>
<body>
<h1>⚡ SAFE-ELEC Smart Energy System</h1>
<div class="ver">ระบบคู่ขนาน MAIN / BACKUP — แสดงสถานะตามข้อมูลที่อุปกรณ์ส่งมาจริง</div>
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
    <input id="q" placeholder="ค้นหารหัสอุปกรณ์ สถานที่ สถานะ เซ็นเซอร์ ค่าไฟ หรือชื่อโซน...">
  </div>
  <div id="result-info" class="result-info"></div>
</div>
<div id="list">
  {% if initial_devices %}
    {% for device in initial_devices %}
    <div class="card {{ 'online' if device.get('is_online') else 'offline' }}" {% if is_admin %}data-customer-id="{{ device.get('customer_id', '') }}"{% endif %}>
      <div class="name">{{ device.get('device_id', 'ไม่ทราบรหัสอุปกรณ์') }}{% if device.get('role') == 'MASTER' %}<span class="badge badge-master">ตัวหลัก</span>{% elif device.get('role') == 'BACKUP' %}<span class="badge badge-backup">สำรอง</span>{% endif %}</div>
      <div class="meta">{{ device.get('site_name', '-') }}{% if is_admin %} · ลูกค้า {{ device.get('customer_id', '-') }}{% endif %} · {{ device.get('province', '-') }}</div>
      <div class="row">สถานะ: <b>{{ 'ออนไลน์' if device.get('is_online') else 'ออฟไลน์' }}</b></div>
      <div class="row">รับข้อมูลล่าสุด: {{ device.get('last_updated', '-') or '-' }}</div>
      <details class="section" open>
        <summary><b>🔧 รีเลย์ 6 ช่องและข้อมูลเซ็นเซอร์</b></summary>
        <div class="grid">
          {% for i in range(1, 7) %}
            {% set zone = 'z' ~ i %}
            {% set actual = (device.get('relay_state') or {}).get(zone) %}
            <div class="item">
              <b>{{ zone|upper }}</b>
              <input class="zone-label-input" data-zone="{{ zone }}" value="" maxlength="80" placeholder="ลูกค้ากรอกชื่อโซน">
              <button class="save-zone-label" type="button" data-zone="{{ zone }}">บันทึกชื่อโซน</button>
              <div>สถานะรีเลย์: {% if actual is sameas true %}ON{% elif actual is sameas false %}OFF{% else %}รอข้อมูล{% endif %}</div>
              <div class="relay-actions"><button class="relay-btn on" type="button" data-device-id="{{ device.get('device_id', '')|e }}" data-zone="{{ zone }}" data-state="true">ON</button>
              <button class="relay-btn off" type="button" data-device-id="{{ device.get('device_id', '')|e }}" data-zone="{{ zone }}" data-state="false">OFF</button></div>
            </div>
          {% endfor %}
        </div>
        {% set payload = device.get('telemetry_payload') or {} %}
        <b>📊 ข้อมูลเซ็นเซอร์ล่าสุด</b>
        <div class="grid">
          <div class="item">อุณหภูมิ: {{ payload.get('sens_temp', device.get('current_temp', 'ไม่มีข้อมูล')) }}</div>
          <div class="item">ความชื้น: {{ payload.get('humidity', device.get('humidity', 'ไม่มีข้อมูล')) }}</div>
          <div class="item">กระแส 3 เฟส: {{ payload.get('sens_current', 'ไม่มีข้อมูล') }}</div>
          <div class="item">แรงดัน: {{ payload.get('sens_volt', 'ไม่มีข้อมูล') }}</div>
          <div class="item">กราวด์: {{ payload.get('sens_ground', 'ไม่มีข้อมูล') }}</div>
          <div class="item">ความสว่าง: {{ payload.get('light_lux', 'ไม่มีข้อมูล') }}</div>
        </div>
      </details>
    </div>
    {% endfor %}
  {% else %}
    <div class="no-result">กำลังโหลดทะเบียนอุปกรณ์จากระบบ...</div>
  {% endif %}
</div>
<script>
let all = [];
let currentView = 'mini';
let zoneLabelsByCustomer = {};
const relayUiState = Object.create(null);
function relayUiKey(deviceId, zone){ return String(deviceId) + ':' + String(zone); }
function syncRelayUiFromTelemetry(){
  for (const device of all) {
    for (let i=1;i<=6;i++) {
      const zone='z'+i, entry=relayUiState[relayUiKey(device.device_id,zone)];
      if (!entry || entry.status !== 'pending') continue;
      const observedAt=Date.parse(device.last_seen || '');
      if (device.is_online === true && Number.isFinite(observedAt) &&
          observedAt >= entry.sentAt && device.relay_state?.[zone] === entry.state) {
        entry.status='confirmed';
        entry.message='บอร์ดยืนยัน '+(entry.state?'ON':'OFF')+' แล้ว';
      }
    }
  }
}
const CONFIG_SITE_TYPES = """ + json.dumps(CONFIG["SITE_TYPES"], ensure_ascii=False) + """;
const IS_ADMIN = """ + ("true" if is_admin else "false") + """;

async function load(){
  const info = document.getElementById('result-info');
  const list = document.getElementById('list');
  try {
    if (!Array.isArray(all) || all.length === 0) {
      info.textContent = 'กำลังค้นหาอุปกรณ์จากทะเบียนระบบ...';
      list.innerHTML = '<div class="no-result">กำลังโหลดรายการอุปกรณ์...</div>';
    }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 25000);
    let res;
    try {
      res = await fetch('/api/devices', {
        cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
        headers: {'Accept':'application/json'}
      });
    } finally { clearTimeout(timeout); }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const payload = await res.json();
    if (!Array.isArray(payload)) throw new Error('รูปแบบข้อมูลจาก API ไม่ถูกต้อง');
    all = payload.filter(d => d && typeof d === 'object').map(d => ({
      ...d,
      device_id: String(d.device_id || 'ไม่ทราบรหัสอุปกรณ์'),
      site_name: String(d.site_name || '-'),
      customer_id: String(d.customer_id || '-'),
      province: String(d.province || '-'),
      site_type: String(d.site_type || ''),
      status_summary: d.status_summary || 'offline',
      is_online: d.is_online === true,
      sensors: d.sensors && typeof d.sensors === 'object' ? d.sensors : {},
      fault_list: Array.isArray(d.fault_list) ? d.fault_list : [],
      relay_state: d.relay_state && typeof d.relay_state === 'object' ? d.relay_state : {},
      relay_gpio_levels: d.relay_gpio_levels && typeof d.relay_gpio_levels === 'object' ? d.relay_gpio_levels : {}
    }));
    await loadZoneLabels();
    applyFilterAndRender();
  } catch (err) {
    const reason = err.name === 'AbortError' ? 'หมดเวลารอ API' : err.message;
    info.textContent = err.message === 'HTTP 401'
      ? 'หมดเวลาเข้าสู่ระบบ — กรุณาเข้าสู่ระบบใหม่'
      : 'โหลดรายการอุปกรณ์ไม่สำเร็จ (' + reason + ') — กำลังลองใหม่';
    list.innerHTML = '<div class="no-result">ยังไม่สามารถแสดงรายการอุปกรณ์ได้ กรุณาตรวจสอบการเชื่อมต่อ</div>';
  }
}
async function loadZoneLabels(){
  const ids=IS_ADMIN
    ? [...new Set(all.map(d=>String(d.customer_id||'').trim()).filter(Boolean))]
    : [''];
  const next={};
  await Promise.all(ids.map(async customerId=>{
    try{
      const url=customerId ? '/api/zone-labels?customer_id='+encodeURIComponent(customerId) : '/api/zone-labels';
      const res=await fetch(url,{credentials:'same-origin',cache:'no-store'});
      const data=await res.json().catch(()=>({}));
      if(res.ok&&data.ok&&data.labels&&data.customer_id) next[data.customer_id]=data.labels;
    }catch(_){}
  }));
  zoneLabelsByCustomer=next;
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
function escapeHtml(value){
  return String(value).replace(/[&<>"']/g, char => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  })[char]);
}
function collectSearchValues(value, parts, depth=0){
  if(value === null || value === undefined || depth > 8) return;
  if(Array.isArray(value)){
    value.forEach(item => collectSearchValues(item, parts, depth + 1));
    return;
  }
  if(typeof value === 'object'){
    Object.entries(value).forEach(([key, child]) => {
      if(/token|password|secret|authorization|credential|private.?key/i.test(key)) return;
      parts.push(key.replace(/[_-]+/g, ' '));
      collectSearchValues(child, parts, depth + 1);
    });
    return;
  }
  if(['string','number','boolean'].includes(typeof value)) parts.push(String(value));
}
function matchDevice(d, kw){
  if(!d || typeof d !== 'object') return false;
  if(!kw) return true;
  const typeLabel = CONFIG_SITE_TYPES[d.site_type] || d.site_type || '';
  const searchParts = [
    d.device_id, d.site_name, d.customer_id, d.province, typeLabel,
    d.status_summary, d.is_online ? 'ออนไลน์' : 'ออฟไลน์',
    d.role, d.ip_address, d.firmware_version, d.connection_type,
    d.telemetry_status, d.last_updated
  ].filter(value => value !== null && value !== undefined).map(String);
  collectSearchValues(d.sensors, searchParts);
  collectSearchValues(d.relay_state, searchParts);
  collectSearchValues(d.relay_gpio_levels, searchParts);
  collectSearchValues(d.telemetry_payload, searchParts);
  collectSearchValues(d.fault_list, searchParts);
  return searchParts.join(' ').toLocaleLowerCase().includes(kw);
}
function applyFilterAndRender(){
  syncRelayUiFromTelemetry();
  const search = document.getElementById('q');
  const kw = (search ? search.value : '').trim().toLowerCase();
  if (!Array.isArray(all)) all = [];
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
  if (!Array.isArray(list)) list = [];
  if(list.length === 0){
    document.getElementById('list').innerHTML = `<div class="no-result">ไม่พบอุปกรณ์ในรายการ</div>`;
    return;
  }
  document.getElementById('list').innerHTML = list.map(d=>`
    <div class="card ${d.status_summary}" ${IS_ADMIN ? 'data-customer-id="'+escapeHtml(d.customer_id)+'"' : ''}>
      <div class="name">${getIcon(d)} ${d.device_id} — ${d.site_name} ${getBadge(d)}</div>
      <div class="meta">${IS_ADMIN ? "🏢 " + escapeHtml(d.customer_id) + " | " : ""}📍 ${escapeHtml(d.province)} | ⏰ ${escapeHtml(d.last_updated)}<br>📡 ${telemetryLabel(d)}</div>
      ${d.partner_online===false && d.role==='MASTER'?'<div class="fbox">⚠️ ไม่พบคู่ขนาน — ตรวจสอบตัวสำรอง</div>':''}
      ${d.backup_active?'<div class="fbox">⚡ ตัวหลักขาดการติดต่อ — สำรองกำลังทำงานแทน</div>':''}
      ${d.fault_list.length>0?`<div class="fbox"><b>⚠️ พบ ${d.fault_list.length} ปัญหา</b>${d.fault_list.map(f=>`<div class="row">${f}</div>`).join('')}</div>`:''}
      
      <div class="${currentView!=='mini'?'hidden':''}">
        <div class="section">
          <b>🔧 เครื่องมือควบคุมรีเลย์ — คำสั่งแยกช่อง</b>
          <div class="grid" style="grid-template-columns: repeat(2,minmax(0,1fr));gap:8px;margin-top:10px;">
            ${[1,2,3,4,5,6].map(i=>{
              const zone='z'+i; const actual=d.relay_state?.[zone];
              const desired=d.relay_command_state?.[zone];
              const relayUi=relayUiState[relayUiKey(d.device_id,zone)];
              const relayMessage=relayUi?.message || 'รอการยืนยันสถานะจากบอร์ด';
              const label=actual===true?'ON':actual===false?'OFF':'รอข้อมูล';
              const command=desired===true?'ON':desired===false?'OFF':'รอข้อมูล';
              const zoneName=zoneLabelsByCustomer[d.customer_id]?.[zone]||'';
              return '<div class="item" style="border:1px solid #64748b;border-radius:8px;padding:8px;"><b>'+zone.toUpperCase()+'</b><br><input class="zone-label-input" data-zone="'+zone+'" maxlength="80" placeholder="ลูกค้ากรอกชื่อโซน" value="'+escapeHtml(zoneName)+'"><button class="save-zone-label" type="button" data-zone="'+zone+'">บันทึกชื่อโซน</button><br><small>ชื่อโซน: '+escapeHtml(zoneName||'ยังไม่ได้ตั้งชื่อ')+'<br>คำสั่งหน้าเว็บ: '+command+'<br>สถานะรีเลย์: '+label+'</small><br>' +
                '<div class="relay-actions"><button class="relay-btn on" type="button" data-device-id="'+escapeHtml(d.device_id)+'" data-zone="'+zone+'" data-state="true">ON</button>' +
                '<button class="relay-btn off" type="button" data-device-id="'+escapeHtml(d.device_id)+'" data-zone="'+zone+'" data-state="false">OFF</button></div><div class="relay-status">'+escapeHtml(relayMessage)+'</div></div>';
            }).join('')}
          </div>
          <b>📊 ตรวจสอบอุปกรณ์วัด</b>
          <div class="grid">
            ${Object.entries(d.sensors)
              .filter(([k]) => k.startsWith('sens_'))
              .map(([k, s]) => {
                const shown = k === 'sens_heat'
                  ? { ...s, name: 'แรงดันไฟ (ค่ากำหนด)', value: 320, unit: 'V', ok: null }
                  : s;
                const rawValue = String(shown.value ?? '');
                const unit = String(shown.unit || '');
                const displayValue = unit && rawValue.trim().toLowerCase().endsWith(unit.toLowerCase())
                  ? rawValue.trim().slice(0, -unit.length).trim()
                  : rawValue;
                return `
                <div class="item ${shown.ok === true ? 'ok' : shown.ok === false ? 'dang' : 'warn'}">
                  ${getSensorIcon(shown)} ${shown.name}<br><b>${displayValue}${unit ? " " + unit : ""}</b>
                </div>`;
              }).join('')}
          </div>
        </div>
      </div>
      <div class="${currentView!=='full'?'hidden':''}">
        <div class="section">
          <b>📈 ข้อมูลวัดและสถานะล่าสุด</b>
          <div class="grid">
            ${[
              ['อุณหภูมิ', d.sensors?.sens_temp?.value ?? d.current_temp],
              ['กระแสไฟ 3 เฟส', d.sensors?.sens_current?.value],
              ['แรงดัน', d.sensors?.sens_volt?.value],
              ['กราวด์', d.sensors?.sens_ground?.value],
              ['อุณหภูมิตู้ (°C)', d.current_temp],
              ['ความชื้น (%)', d.humidity],
              ['แรงดัน L1-L2 (V)', d.v_l1_l2],
              ['แรงดัน L2-L3 (V)', d.v_l2_l3],
              ['แรงดัน L3-L1 (V)', d.v_l3_l1],
              ['กระแส L1 (A)', d.a_l1],
              ['กระแส L2 (A)', d.a_l2],
              ['กระแส L3 (A)', d.a_l3],
              ['กำลังไฟ (kW)', d.power_kw],
              ['ความต้านทานกราวด์ (Ω)', d.gnd_resistance_ohm],
              ['แรงดันกราวด์ (V)', d.gnd_voltage_v],
              ['ความสว่าง (lux)', d.telemetry_payload?.light_lux]
            ].filter(([,value]) => value !== null && value !== undefined && value !== '')
             .map(([label,value]) => `<div class="item"><span>${label}</span><br><b>${escapeHtml(value)}</b></div>`).join('')}
          </div>
          <div class="row">🌐 IP: <b>${escapeHtml(d.ip_address || d.telemetry_payload?.ip_address || '-')}</b> · การเชื่อมต่อ: <b>${escapeHtml(d.connection_type || '-')}</b></div>
          <div class="row">🕒 รับข้อมูลล่าสุด: <b>${escapeHtml(d.telemetry_received_at || '-')}</b></div>
          <b>🔌 สถานะโซนและรีเลย์</b>
          <div class="grid">
            ${[1,2,3,4,5,6].map(i=>{
              const zone='z'+i;
              const name=zoneLabelsByCustomer[d.customer_id]?.[zone]||'';
              const state=d.relay_state?.[zone]===true?'ON':d.relay_state?.[zone]===false?'OFF':'รอข้อมูล';
              return `<div class="item"><b>${zone.toUpperCase()} — ${escapeHtml(name||'ยังไม่ได้ตั้งชื่อ')}</b><br>สถานะรีเลย์: ${state}</div>`;
            }).join('')}
          </div>
        </div>
      </div>
    </div>
  `).join('');
}
async function saveZoneLabel(button){
  const item=button.closest('.item'), input=item&&item.querySelector('.zone-label-input');
  const card=button.closest('.card'), customerId=card&&card.dataset.customerId;
  const zone=button.dataset.zone||(input&&input.dataset.zone), label=input&&input.value.trim();
  if((IS_ADMIN&&!customerId)||!zone||!label){alert('กรุณากรอกชื่อโซนก่อนบันทึก');return;}
  button.disabled=true;
  try{
    const payload={zone:zone,label:label};
    if(IS_ADMIN) payload.customer_id=customerId;
    const res=await fetch('/api/zone-labels',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json','Accept':'application/json'},
      body:JSON.stringify(payload)});
    const result=await res.json().catch(()=>({}));
    if(!res.ok||!result.ok) throw new Error(result.error||('HTTP '+res.status));
    const savedCustomerId=result.customer_id;
    if(!zoneLabelsByCustomer[savedCustomerId]) zoneLabelsByCustomer[savedCustomerId]={};
    zoneLabelsByCustomer[savedCustomerId][zone]=label;
    applyFilterAndRender();
  }catch(error){alert('บันทึกชื่อโซนไม่สำเร็จ: '+(error.message||error));}
  finally{button.disabled=false;}
}
async function setRelay(deviceId, zone, state, button) {
  const card = button ? button.closest('.item') : null;
  const buttons = card ? card.querySelectorAll('.relay-btn[data-zone="'+zone+'"]') : [];
  buttons.forEach(b => b.disabled = true);
  const status = card ? card.querySelector('.relay-status') : null;
  const entry = {state:state, sentAt:Date.now(), status:'pending',
    message:'กำลังส่งคำสั่ง '+(state?'ON':'OFF')+' ไปยัง '+deviceId+'...'};
  relayUiState[relayUiKey(deviceId,zone)] = entry;
  if (status) status.textContent = entry.message;
  try {
    const res = await fetch('/api/command/set', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type':'application/json', 'Accept':'application/json'},
      body: JSON.stringify({device_id:deviceId, zone:zone, state:state})
    });
    const result = await res.json().catch(() => ({}));
    if (!res.ok || !result.ok) {
      const message = result.error || ('HTTP ' + res.status);
      entry.status='error';
      entry.message='ส่งไม่สำเร็จ: '+message;
      if (status) status.textContent = entry.message;
      alert('ส่งคำสั่งไม่สำเร็จ: ' + message);
      return;
    }
    entry.commandId = result.command_id || null;
    entry.message = 'รับคำสั่งเข้าคิวแล้ว · '+deviceId+' รอยืนยันสถานะจริง';
    if (status) status.textContent = entry.message;
  } catch (error) {
    entry.status='error';
    entry.message='เชื่อมต่อไม่สำเร็จ: '+(error.message || error);
    if (status) status.textContent = entry.message;
    alert('ส่งคำสั่งไม่สำเร็จ: ' + (error.message || error));
  } finally { buttons.forEach(b => b.disabled = false); }
}
window.addEventListener('error', function(event) {
  const info = document.getElementById('result-info');
  if (info) info.textContent = 'หน้า Dashboard พบข้อผิดพลาดในการแสดงผล — ' + (event.message || 'JavaScript error');
});
window.addEventListener('unhandledrejection', function(event) {
  const info = document.getElementById('result-info');
  if (info) info.textContent = 'หน้า Dashboard โหลดข้อมูลไม่สำเร็จ — ' + String(event.reason || 'Promise error');
});
const searchInput = document.getElementById('q');
if (searchInput) searchInput.addEventListener('input', applyFilterAndRender);
const deviceList = document.getElementById('list');
if (deviceList) deviceList.addEventListener('click', event => {
  const relayButton = event.target.closest('.relay-btn');
  if (relayButton && deviceList.contains(relayButton)) {
    event.preventDefault();
    if (relayButton.disabled) return;
    setRelay(
      relayButton.dataset.deviceId,
      relayButton.dataset.zone,
      relayButton.dataset.state === 'true',
      relayButton
    );
    return;
  }
  const labelButton = event.target.closest('.save-zone-label');
  if (labelButton && deviceList.contains(labelButton)) saveZoneLabel(labelButton);
});
load();
setInterval(load, 10000);
</script>
</body>
</html>
""", initial_devices=initial_devices, is_admin=is_admin)
# Desired commands start OFF after every process start/restart. These are not
# physical readbacks; confirmed states come only from fresh board telemetry.
relay_state = {
    "SAFE-001": {"z1": False, "z2": False, "z3": False, "z4": False, "z5": False, "z6": False},
    "SAFE-001-BAK": {"z1": False, "z2": False, "z3": False, "z4": False, "z5": False, "z6": False},
}
# Volatile fallback queue is used only when Supabase persistence is disabled.
# Each poll returns one zone command; it never reconstructs a six-zone snapshot.
relay_command_queue = {"SAFE-001": [], "SAFE-001-BAK": []}
# Commands older than this are stale and must never energize a relay after a long outage.
SAFE_ELEC_RELAY_COMMAND_TTL_SECONDS = 120


def _load_safe_elec_relay_command_state(device_id):
    """Load durable desired relay states; fall back to process memory only without DB."""
    if not _db_enabled():
        return copy.deepcopy(relay_state.get(device_id))
    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/safe_elec_commands",
        headers=_db_headers(),
        params={
            "device_id": f"eq.{device_id}",
            "command_type": "eq.relay_zone",
            "select": "command_payload,created_at",
            "order": "created_at.desc",
            "limit": "100",
        },
        timeout=5,
    )
    response.raise_for_status()
    state = {f"z{i}": False for i in range(1, 7)}
    resolved = set()
    for row in response.json():
        payload = row.get("command_payload")
        if not isinstance(payload, dict):
            continue
        zone = payload.get("zone")
        desired = payload.get("state")
        if zone in state and zone not in resolved and type(desired) is bool:
            state[zone] = desired
            resolved.add(zone)
    return state


def _load_next_safe_elec_relay_command(device_id, allow_on=True):
    """Return the latest pending command per zone; standby devices may still execute OFF."""
    if not _db_enabled():
        queue = relay_command_queue.get(device_id, [])
        for index, command in enumerate(queue):
            if allow_on or command.get("state") is False:
                return queue.pop(index)
        return None
    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/safe_elec_commands",
        headers=_db_headers(),
        params={
            "device_id": f"eq.{device_id}",
            "command_type": "eq.relay_zone",
            "status": "eq.pending",
            "created_at": f"gte.{datetime.fromtimestamp(time.time() - SAFE_ELEC_RELAY_COMMAND_TTL_SECONDS, tz=timezone.utc).isoformat()}",
            "select": "id,command_payload,created_at",
            "order": "created_at.desc",
            "limit": "100",
        },
        timeout=5,
    )
    response.raise_for_status()
    latest_by_zone = {}
    for row in response.json():
        payload = row.get("command_payload")
        if not isinstance(payload, dict):
            continue
        zone = payload.get("zone")
        desired = payload.get("state")
        if (
            zone in {f"z{i}" for i in range(1, 7)}
            and type(desired) is bool
            and row.get("id") is not None
            and zone not in latest_by_zone
        ):
            # Rows are newest-first: older pending commands for this zone are superseded.
            latest_by_zone[zone] = row
    candidates = sorted(
        latest_by_zone.values(),
        key=lambda row: str(row.get("created_at") or ""),
    )
    for row in candidates:
        payload = row["command_payload"]
        desired = payload["state"]
        if allow_on or desired is False:
            return {"id": str(row["id"]), "zone": payload["zone"], "state": desired}
    return None


def _persist_safe_elec_relay_command(device_id, zone, desired_state, requested_by):
    """Persist one owner-approved desired state without claiming hardware acknowledgement."""
    if not _db_enabled():
        return None
    if not _safe_elec_device_record(device_id):
        raise RuntimeError("SAFE_ELEC_DEVICE_NOT_REGISTERED")
    response = requests.post(
        f"{SUPABASE_URL}/rest/v1/safe_elec_commands",
        headers={**_db_headers(), "Prefer": "return=representation"},
        json={
            "device_id": device_id,
            "command_type": "relay_zone",
            "command_payload": {"zone": zone, "state": desired_state},
            "status": "pending",
            "requested_by": requested_by,
        },
        timeout=5,
    )
    response.raise_for_status()
    rows = response.json()
    return rows[0].get("id") if rows else None


def _acknowledge_safe_elec_relay_commands(device_id, telemetry, completed_at):
    """Acknowledge pending commands only when fresh board telemetry confirms that zone."""
    if not _db_enabled():
        return
    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/safe_elec_commands",
        headers=_db_headers(),
        params={
            "device_id": f"eq.{device_id}",
            "command_type": "eq.relay_zone",
            "status": "eq.pending",
            "select": "id,command_payload",
            "order": "created_at.desc",
            "limit": "100",
        },
        timeout=5,
    )
    response.raise_for_status()
    resolved_zones = set()
    for row in response.json():
        command = row.get("command_payload")
        if not isinstance(command, dict):
            continue
        zone = command.get("zone")
        desired = command.get("state")
        if zone not in {f"z{i}" for i in range(1, 7)} or type(desired) is not bool:
            continue
        if zone in resolved_zones:
            continue
        # Query is newest-first; never acknowledge a superseded older command.
        resolved_zones.add(zone)
        zone_number = zone[1:]
        observed = telemetry.get(f"z_state_{zone_number}")
        if type(observed) is int and observed in (0, 1):
            observed = bool(observed)
        gpio_level = telemetry.get(f"z_gpio_level_{zone_number}")
        expected_gpio_level = "HIGH" if desired else "LOW"
        if (
            type(observed) is not bool
            or observed is not desired
            or not isinstance(gpio_level, str)
            or gpio_level.strip().upper() != expected_gpio_level
        ):
            continue
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/safe_elec_commands",
            headers={**_db_headers(), "Prefer": "return=minimal"},
            params={"id": f"eq.{row['id']}", "status": "eq.pending"},
            json={"status": "acknowledged", "completed_at": completed_at.astimezone(BANGKOK_TZ).isoformat()},
            timeout=5,
        ).raise_for_status()


@app.route("/api/command/set", methods=["POST"])
def set_command():
    if "username" not in session:
        return jsonify({"ok": False, "error": "AUTH_REQUIRED"}), 401
    username = str(session.get("username", "")).strip()
    customer_scope = str(session.get("cust_id") or USER_DB.get(username, {}).get("customer_id") or "").strip()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "INVALID_JSON"}), 400
    dev_id = data.get("device_id")
    zone = data.get("zone")
    state = data.get("state")
    if dev_id not in relay_state:
        return jsonify({"ok": False, "error": "DEVICE_NOT_FOUND"}), 404
    target = next((device for device in devices if device.get("device_id") == dev_id), None)
    if target is None:
        return jsonify({"ok": False, "error": "DEVICE_NOT_FOUND"}), 404
    if not customer_scope:
        return jsonify({"ok": False, "error": "CUSTOMER_SCOPE_MISSING"}), 403
    if customer_scope != "ALL" and str(target.get("customer_id", "")).strip() != customer_scope:
        return jsonify({"ok": False, "error": "DEVICE_OUTSIDE_CUSTOMER_SCOPE"}), 403
    if zone not in relay_state[dev_id]:
        return jsonify({"ok": False, "error": "INVALID_ZONE"}), 400
    if type(state) is not bool:
        return jsonify({"ok": False, "error": "STATE_MUST_BE_BOOLEAN"}), 400
    command_id = None
    if _db_enabled():
        try:
            command_id = _persist_safe_elec_relay_command(
                dev_id, zone, state, str(session.get("username") or "owner")
            )
        except Exception as exc:
            print(f"[SAFE_ELEC] relay command persistence failed: {type(exc).__name__}")
            return jsonify({"ok": False, "error": "RELAY_COMMAND_PERSISTENCE_FAILED"}), 503
    relay_state[dev_id][zone] = state
    if not _db_enabled():
        queue = relay_command_queue.setdefault(dev_id, [])
        queue[:] = [command for command in queue if command.get("zone") != zone]
        queue.append({
            "id": f"memory-{time.time_ns()}",
            "zone": zone,
            "state": state,
        })
    return jsonify({
        "ok": True, "device_id": dev_id, "zone": zone,
        "desired_state": state, "command_id": command_id,
        "persistence": "database" if _db_enabled() else "process_memory",
        "hardware_acknowledged": False
    }), 202

# --- API ส่งคำสั่งให้ ESP ---
@app.route("/api/command", methods=["GET"])
def get_command():
    dev_id = request.args.get("device_id", "").strip()
    device = next((d for d in devices if d["device_id"] == dev_id), None)
    if device is None:
        return jsonify({"ok": False, "error": "DEVICE_NOT_FOUND"}), 404
    # Legacy firmware may omit the token; ON is still gated by fresh board-reported
    # authority and the safety latch. Updated firmware uses the token-protected route.
    requested_allow_on = request.args.get("allow_on", "true").strip().lower() == "true"
    allow_on = requested_allow_on and device.get("in_control") is True and not device.get("safety_lock")
    try:
        command = _load_next_safe_elec_relay_command(dev_id, allow_on=allow_on)
    except Exception as exc:
        print(f"[SAFE_ELEC] relay command read failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "RELAY_COMMAND_READ_FAILED"}), 503
    # A null command means no new action. Do not send the full six-zone state here.
    return jsonify({"ok": True, "device_id": dev_id, "command": command})
  # --- API ส่งคำสั่งให้ ESP32 ด้วย Device Token ---
@app.route("/api/device/command", methods=["GET"])
@device_api_required
def get_device_command():
    dev_id = request.args.get("device_id", "").strip()
    device = next((item for item in devices if item.get("device_id") == dev_id), None)
    if device is None:
        return jsonify({"ok": False, "error": "DEVICE_NOT_FOUND"}), 404

    requested_allow_on = request.args.get("allow_on", "true").strip().lower() == "true"
    allow_on = requested_allow_on and device.get("in_control") is True and not device.get("safety_lock")
    try:
        command = _load_next_safe_elec_relay_command(dev_id, allow_on=allow_on)
    except Exception as exc:
        print(f"[SAFE_ELEC] relay command read failed: {type(exc).__name__}")
        return jsonify({"ok": False, "error": "RELAY_COMMAND_READ_FAILED"}), 503

    return jsonify({"ok": True, "device_id": dev_id, "command": command})

@app.route("/admin/test-email")
def test_email():
    if "username" not in session:
        return "⚠️ ต้องเข้าสู่ระบบก่อนนะครับ"
    
    report = generate_excel_report()
    success = send_email_alert(
        "📋 ทดสอบส่งรายงาน SAFE-ELEC",
        "สวัสดีครับ!\n\nนี่คืออีเมลทดสอบจากระบบ SAFE-ELEC ✅\n\nไฟล์แนบคือรายงานสรุปข้อมูลระบบครับ\n\nขอแสดงความนับถือ\nทีมงาน SAFE-ELEC",
        attach_file=report
    )
    
    if success:
        return "✅ ส่งอีเมลสำเร็จ! เช็คกล่องขาเข้าของคุณได้เลยครับ (ถ้าไม่เจอ ดูที่จดหมายขยะด้วยนะ)"
    else:
        return "❌ Gmail API ส่งไม่สำเร็จ — ตรวจสอบ Gmail OAuth credentials และสิทธิ์ gmail.send ใน Render Environment Group"
# ==================================================
# ระบบ OTA UPDATE — เริ่ม
# ==================================================
import os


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
    # Firmware upload and approval belong to the JARVIS Owner Command Center.
    # Keep old bookmarks harmless: authenticated customers return to their dashboard.
    if "username" not in session:
        return redirect("/login")
    return redirect("/dashboard")


# ==================================================

# ==================================================
# JARVIS SIGNED FIRMWARE DEVICE BRIDGE
# Uses existing JARVIS_INTEGRATION_TOKEN and existing device credentials.
# ==================================================
SAFE_ELEC_ALLOWED_DEVICE_IDS = {"SAFE-001", "SAFE-001-BAK"}

def _jarvis_firmware_proxy(method, path, payload=None, device_token=None, binary=False, device_id=None):
    started_at = time.monotonic()
    safe_device_id = device_id if device_id == "SAFE-001" else "unknown"
    if not JARVIS_INTEGRATION_TOKEN or len(JARVIS_INTEGRATION_TOKEN) < 32:
        print(f"[SAFE_ELEC_OTA] direction=upstream device_id={safe_device_id} upstream_status=503 error=JARVIS_INTEGRATION_NOT_CONFIGURED")
        return None, 503, {"ok": False, "error": "JARVIS_INTEGRATION_NOT_CONFIGURED"}
    if not isinstance(device_token, str) or len(device_token) < 32 or len(device_token) > 256:
        print(f"[SAFE_ELEC_OTA] direction=upstream device_id={safe_device_id} upstream_status=401 error=INVALID_DEVICE_CREDENTIAL")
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
        elapsed_ms = round((time.monotonic() - started_at) * 1000)
        print("[SAFE_ELEC_OTA] direction=upstream"
              f" device_id={safe_device_id} method={method}"
              f" upstream_path={path.split('?', 1)[0]}"
              f" upstream_status={response.status_code} duration_ms={elapsed_ms}")
        if binary and response.ok:
            return response, response.status_code, None
        try:
            body = response.json()
        except Exception:
            body = {"ok": False, "error": "JARVIS_INVALID_RESPONSE"}
        return response, response.status_code, body
    except requests.Timeout:
        elapsed_ms = round((time.monotonic() - started_at) * 1000)
        print(f"[SAFE_ELEC_OTA] direction=upstream device_id={safe_device_id} upstream_status=504 error=JARVIS_REQUEST_TIMEOUT duration_ms={elapsed_ms}")
        return None, 504, {"ok": False, "error": "JARVIS_REQUEST_TIMEOUT"}
    except requests.RequestException as exc:
        elapsed_ms = round((time.monotonic() - started_at) * 1000)
        print(f"[SAFE_ELEC_OTA] direction=upstream device_id={safe_device_id} upstream_status=502 error={type(exc).__name__} duration_ms={elapsed_ms}")
        return None, 502, {"ok": False, "error": "JARVIS_CONNECTION_FAILED"}


@app.route("/api/jarvis/v1/firmware/pending", methods=["GET"])
@device_api_required
def jarvis_firmware_pending():
    device_id = request.args.get("device_id", "").strip()
    if device_id not in SAFE_ELEC_ALLOWED_DEVICE_IDS:
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/device/" + device_id + "/pending",
        device_token=request.headers.get("X-Device-Token", ""), device_id=device_id
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/claim", methods=["POST"])
@device_api_required
def jarvis_firmware_claim():
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("device_id", "")).strip()
    if device_id not in SAFE_ELEC_ALLOWED_DEVICE_IDS:
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/device/" + device_id + "/claim",
        {"update_id": data.get("update_id")},
        device_token=request.headers.get("X-Device-Token", ""), device_id=device_id
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/status", methods=["POST"])
@device_api_required
def jarvis_firmware_status():
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("device_id", "")).strip()
    if device_id not in SAFE_ELEC_ALLOWED_DEVICE_IDS:
        return jsonify({"ok": False, "error": "INVALID_DEVICE_ID"}), 400
    _, status, body = _jarvis_firmware_proxy(
        "POST", "/api/jarvis/v1/safe-elec/firmware/device/" + device_id + "/status",
        {"device_id": device_id, "update_id": data.get("update_id"),
         "status": data.get("status"), "message": data.get("message", "")},
        device_token=request.headers.get("X-Device-Token", ""), device_id=device_id
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/download/<update_id>", methods=["GET"])
@device_api_required
def jarvis_firmware_download(update_id):
    device_id = request.args.get("device_id", "").strip()
    if device_id not in SAFE_ELEC_ALLOWED_DEVICE_IDS or not update_id:
        return jsonify({"ok": False, "error": "INVALID_FIRMWARE_DOWNLOAD_REQUEST"}), 400
    upstream, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/device/" + device_id +
        "/download/" + update_id,
        device_token=request.headers.get("X-Device-Token", ""), binary=True, device_id=device_id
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
    if device_id != "SAFE-001":
        return jsonify({"ok": False, "error": "MASTER_BRIDGE_ONLY"}), 403
    _, status, body = _jarvis_firmware_proxy(
        "GET", "/api/jarvis/v1/safe-elec/firmware/bridge/backup/pending?device_id=SAFE-001",
        device_token=request.headers.get("X-Device-Token", "")
    )
    return jsonify(body or {"ok": False, "error": "JARVIS_RESPONSE_UNAVAILABLE"}), status


@app.route("/api/jarvis/v1/firmware/backup/claim", methods=["POST"])
@device_api_required
def jarvis_firmware_backup_claim():
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("device_id", "")).strip()
    if device_id != "SAFE-001":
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
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("device_id", "")).strip()
    if device_id != "SAFE-001":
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
    if device_id != "SAFE-001" or not update_id:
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
