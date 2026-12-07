#pragma once

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <Preferences.h>
#include <Update.h>
#include <mbedtls/base64.h>
#include <mbedtls/md.h>
#include <mbedtls/pk.h>
#include <mbedtls/sha256.h>
#include <time.h>

static const char JARVIS_PUBLIC_KEY_PEM[] =
"-----BEGIN PUBLIC KEY-----\n"
"MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEim30CmSWrsIC2bWx8s/XWxJNbvjV\n"
"ZWw4RTFkFgZArJqAdy9aSI7JnljCsvD04fgkNa1eTT7MAxyDEzLfXX/bbw==\n"
"-----END PUBLIC KEY-----\n";

static const uint32_t JARVIS_MAX_FIRMWARE_BYTES = 0x140000UL;
static const char* JARVIS_FIRMWARE_PENDING_PATH = "/api/jarvis/v1/firmware/pending";
static const char* JARVIS_FIRMWARE_CLAIM_PATH = "/api/jarvis/v1/firmware/claim";
static const char* JARVIS_FIRMWARE_STATUS_PATH = "/api/jarvis/v1/firmware/status";

static bool jarvisSafeCanonicalField(const String& value, size_t maxLen = 128) {
  if (value.length() == 0 || value.length() > maxLen) return false;
  for (size_t i = 0; i < value.length(); ++i) {
    const uint8_t c = (uint8_t)value[i];
    if (c < 0x20 || c > 0x7E || c == '"' || c == '\\') return false;
  }
  return true;
}

static bool jarvisIsHexSha256(const String& value) {
  if (value.length() != 64) return false;
  for (size_t i = 0; i < value.length(); ++i) {
    const char c = value[i];
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  }
  return true;
}

static bool jarvisParseIsoUtc(const String& value, time_t& result) {
  if (value.length() != 24 || value[19] != '.' || value[23] != 'Z') return false;
  int year, month, day, hour, minute, second;
  if (sscanf(value.c_str(), "%4d-%2d-%2dT%2d:%2d:%2d",
             &year, &month, &day, &hour, &minute, &second) != 6) return false;
  if (year < 2024 || month < 1 || month > 12 || day < 1 || day > 31 ||
      hour > 23 || minute > 59 || second > 59) return false;
  // Convert UTC calendar date to Unix time without timegm(), which is
  // not exposed by every ESP32 Arduino toolchain configuration.
  int y = year;
  y -= (month <= 2) ? 1 : 0;
  const int era = (y >= 0 ? y : y - 399) / 400;
  const unsigned yoe = (unsigned)(y - era * 400);
  const unsigned mp = (unsigned)(month + (month > 2 ? -3 : 9));
  const unsigned doy = (153U * mp + 2U) / 5U + (unsigned)day - 1U;
  const unsigned doe = yoe * 365U + yoe / 4U - yoe / 100U + doy;
  const int64_t days = (int64_t)era * 146097LL + (int64_t)doe - 719468LL;
  const int64_t epoch = days * 86400LL + hour * 3600LL + minute * 60LL + second;
  if (epoch <= 0 || epoch > INT32_MAX) return false;
  result = (time_t)epoch;
  return true;
}

static bool jarvisVerifyFirmwareManifestForDevice(
    JsonObjectConst manifest,
    const String& expectedDeviceId,
    String& updateId,
    String& firmwareUrl,
    String& nonce,
    uint32_t& firmwareSize,
    String& expectedSha256
) {
  if (manifest["schema"] != "safe-elec-firmware-auth/v1" ||
      manifest["algorithm"] != "ES256" ||
      manifest["issuer"] != "PETCHNAKA-JARVIS-CORE" ||
      manifest["audience"] != "SAFE-ELEC-OTA" ||
      manifest["project_key"] != "safe-elec-v4-2") return false;

  const String deviceId = manifest["device_id"] | "";
  const String role = manifest["device_role"] | "";
  const String customerId = manifest["customer_id"] | "";
  const String version = manifest["firmware_version"] | "";
  updateId = manifest["update_id"] | "";
  nonce = manifest["nonce"] | "";
  expectedSha256 = manifest["firmware_sha256"] | "";
  const String issuedAt = manifest["issued_at"] | "";
  const String expiresAt = manifest["expires_at"] | "";
  const String signatureBase64 = manifest["signature"] | "";
  firmwareUrl = "";
  firmwareSize = manifest["firmware_size_bytes"] | 0;

  if (deviceId != expectedDeviceId || !jarvisSafeCanonicalField(customerId, 64) ||
      !jarvisSafeCanonicalField(updateId, 64) || !jarvisSafeCanonicalField(nonce, 96) ||
      !jarvisSafeCanonicalField(version, 64) || !jarvisIsHexSha256(expectedSha256) ||
      firmwareSize == 0 || firmwareSize > JARVIS_MAX_FIRMWARE_BYTES ||
      signatureBase64.length() < 80 || signatureBase64.length() > 120) return false;

  if ((deviceId == "SAFE-001" && role != "MASTER") ||
      (deviceId == "SAFE-001-BAK" && role != "BACKUP")) return false;

  time_t issuedEpoch = 0, expiresEpoch = 0;
  const time_t now = time(nullptr);
  if (now < 1700000000 || !jarvisParseIsoUtc(issuedAt, issuedEpoch) ||
      !jarvisParseIsoUtc(expiresAt, expiresEpoch) ||
      issuedEpoch > now + 120 || expiresEpoch <= now ||
      expiresEpoch <= issuedEpoch || expiresEpoch - issuedEpoch > 1800) return false;

  // Match Node.js canonicalManifest() property order and compact JSON byte-for-byte.
  String canonical;
  canonical.reserve(900);
  canonical = "{\"schema\":\"safe-elec-firmware-auth/v1\",";
  canonical += "\"algorithm\":\"ES256\",";
  canonical += "\"issuer\":\"PETCHNAKA-JARVIS-CORE\",";
  canonical += "\"audience\":\"SAFE-ELEC-OTA\",";
  canonical += "\"update_id\":\"" + updateId + "\",";
  canonical += "\"project_key\":\"safe-elec-v4-2\",";
  canonical += "\"customer_id\":\"" + customerId + "\",";
  canonical += "\"device_id\":\"" + deviceId + "\",";
  canonical += "\"device_role\":\"" + role + "\",";
  canonical += "\"firmware_version\":\"" + version + "\",";
  canonical += "\"firmware_sha256\":\"" + expectedSha256 + "\",";
  canonical += "\"firmware_size_bytes\":" + String(firmwareSize) + ",";
  canonical += "\"nonce\":\"" + nonce + "\",";
  canonical += "\"issued_at\":\"" + issuedAt + "\",";
  canonical += "\"expires_at\":\"" + expiresAt + "\"}";

  unsigned char signature[80] = {};
  size_t signatureLength = 0;
  if (mbedtls_base64_decode(signature, sizeof(signature), &signatureLength,
      (const unsigned char*)signatureBase64.c_str(), signatureBase64.length()) != 0 ||
      signatureLength < 70 || signatureLength > 72) return false;

  unsigned char digest[32] = {};
  if (mbedtls_md(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256),
      (const unsigned char*)canonical.c_str(), canonical.length(), digest) != 0) return false;

  mbedtls_pk_context publicKey;
  mbedtls_pk_init(&publicKey);
  const int parseResult = mbedtls_pk_parse_public_key(
      &publicKey,
      (const unsigned char*)JARVIS_PUBLIC_KEY_PEM,
      sizeof(JARVIS_PUBLIC_KEY_PEM)
  );
  bool valid = false;
  if (parseResult == 0 && mbedtls_pk_get_bitlen(&publicKey) == 256) {
    valid = mbedtls_pk_verify(&publicKey, MBEDTLS_MD_SHA256,
        digest, sizeof(digest), signature, signatureLength) == 0;
  }
  mbedtls_pk_free(&publicKey);
  return valid;
}

static bool jarvisVerifyFirmwareManifest(
    JsonObjectConst manifest,
    String& updateId,
    String& firmwareUrl,
    String& nonce,
    uint32_t& firmwareSize,
    String& expectedSha256
) {
  return jarvisVerifyFirmwareManifestForDevice(manifest, String(DEVICE_ID),
      updateId, firmwareUrl, nonce, firmwareSize, expectedSha256);
}

static bool jarvisFirmwarePost(const char* path, const String& payload, int& httpCode) {
  if (strlen(SAFE_ELEC_DEVICE_TOKEN) < 32 || WiFi.status() != WL_CONNECTED) return false;
  WiFiClientSecure client;
  client.useBuiltinCACertBundle();
  HTTPClient http;
  http.setConnectTimeout(8000);
  http.setTimeout(10000);
  if (!http.begin(client, String(CLOUD_BASE) + path)) return false;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
  httpCode = http.POST(payload);
  http.end();
  return httpCode >= 200 && httpCode < 300;
}

static bool jarvisFirmwareReport(const String& updateId, const char* status, const String& message = "") {
  StaticJsonDocument<384> doc;
  doc["device_id"] = DEVICE_ID;
  doc["update_id"] = updateId;
  doc["status"] = status;
  doc["message"] = message.substring(0, 240);
  String payload;
  serializeJson(doc, payload);
  int code = 0;
  return jarvisFirmwarePost(JARVIS_FIRMWARE_STATUS_PATH, payload, code);
}

static bool jarvisFirmwareClaim(const String& updateId) {
  StaticJsonDocument<256> doc;
  doc["device_id"] = DEVICE_ID;
  doc["update_id"] = updateId;
  String payload;
  serializeJson(doc, payload);
  int code = 0;
  return jarvisFirmwarePost(JARVIS_FIRMWARE_CLAIM_PATH, payload, code);
}

static void jarvisFirmwareFail(const String& updateId, const String& reason, bool abortUpdate) {
  if (abortUpdate) Update.abort();
  jarvisFirmwareReport(updateId, "failed", reason);
  Serial.printf("[JARVIS OTA] FAILED %s: %s\n", DEVICE_ID, reason.c_str());
}

static bool jarvisFirmwareDownloadAndInstall(
    const String& updateId,
    const String& firmwareUrl,
    uint32_t expectedSize,
    const String& expectedSha256
) {
  WiFiClientSecure client;
  client.useBuiltinCACertBundle();
  HTTPClient http;
  http.setConnectTimeout(12000);
  http.setTimeout(20000);
  if (!http.begin(client, firmwareUrl)) {
    jarvisFirmwareFail(updateId, "HTTPS_BEGIN_FAILED", false);
    return false;
  }
  // The SAFE-ELEC download proxy authenticates each device request.
  // Use the same per-device token already used for pending/claim/status.
  http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);

  const int responseCode = http.GET();
  const int contentLength = http.getSize();
  if (responseCode != HTTP_CODE_OK || contentLength < 0 ||
      (uint32_t)contentLength != expectedSize) {
    http.end();
    jarvisFirmwareFail(updateId, "FIRMWARE_DOWNLOAD_SIZE_OR_HTTP_ERROR", false);
    return false;
  }

  if (!Update.begin(expectedSize, U_FLASH)) {
    http.end();
    jarvisFirmwareFail(updateId, "OTA_PARTITION_BEGIN_FAILED", false);
    return false;
  }

  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  bool ok = mbedtls_sha256_starts(&sha, 0) == 0;
  uint32_t received = 0;
  uint8_t buffer[2048];
  NetworkClient* stream = http.getStreamPtr();
  uint32_t lastProgress = millis();

  while (ok && received < expectedSize) {
    const int availableBytes = stream ? stream->available() : 0;
    if (availableBytes > 0) {
      const size_t wanted = (size_t)min((uint32_t)sizeof(buffer),
          min((uint32_t)availableBytes, expectedSize - received));
      const int count = stream->readBytes(buffer, wanted);
      if (count <= 0 || Update.write(buffer, (size_t)count) != (size_t)count ||
          mbedtls_sha256_update(&sha, buffer, (size_t)count) != 0) {
        ok = false;
        break;
      }
      received += (uint32_t)count;
      lastProgress = millis();
      esp_task_wdt_reset();
    } else {
      if (!http.connected() || millis() - lastProgress > 30000) {
        ok = false;
        break;
      }
      vTaskDelay(pdMS_TO_TICKS(10));
    }
  }

  unsigned char digest[32] = {};
  if (ok && (received != expectedSize || mbedtls_sha256_finish(&sha, digest) != 0)) ok = false;
  mbedtls_sha256_free(&sha);
  http.end();

  String actualSha256;
  static const char hex[] = "0123456789abcdef";
  for (size_t i = 0; i < sizeof(digest); ++i) {
    actualSha256 += hex[digest[i] >> 4];
    actualSha256 += hex[digest[i] & 0x0F];
  }

  if (!ok || actualSha256 != expectedSha256) {
    jarvisFirmwareFail(updateId, "FIRMWARE_SHA256_MISMATCH_OR_DOWNLOAD_INTERRUPTED", true);
    return false;
  }

  if (!jarvisFirmwareReport(updateId, "verified", "ECDSA signature and SHA-256 verified")) {
    jarvisFirmwareFail(updateId, "JARVIS_VERIFIED_STATUS_NOT_RECORDED", true);
    return false;
  }

  if (!Update.end()) {
    jarvisFirmwareFail(updateId, "OTA_FINALIZE_FAILED", true);
    return false;
  }

  const bool completionRecorded = jarvisFirmwareReport(updateId, "completed", "Firmware staged successfully");
  Serial.printf("[JARVIS OTA] %s firmware staged; completion audit=%s\n",
      DEVICE_ID, completionRecorded ? "OK" : "PENDING");
  vTaskDelay(pdMS_TO_TICKS(1200));
  ESP.restart();
  return true;
}

static void jarvisFirmwareOtaTick() {
  // BACKUP firmware is delivered only by MASTER through ROM UART.
  if (!IS_MAIN_DEVICE) return;
  static uint32_t lastPoll = 0;
  if (strlen(SAFE_ELEC_DEVICE_TOKEN) < 32 || WiFi.status() != WL_CONNECTED) return;
  if (millis() - lastPoll < 60000) return;
  lastPoll = millis();
  if (time(nullptr) < 1700000000) return;

  WiFiClientSecure client;
  client.useBuiltinCACertBundle();
  HTTPClient http;
  http.setConnectTimeout(8000);
  http.setTimeout(10000);
  const String url = String(CLOUD_BASE) + JARVIS_FIRMWARE_PENDING_PATH + "?device_id=" + DEVICE_ID;
  if (!http.begin(client, url)) return;
  http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
  const int code = http.GET();
  if (code != HTTP_CODE_OK) {
    http.end();
    return;
  }
  const String response = http.getString();
  http.end();

  DynamicJsonDocument root(3072);
  if (deserializeJson(root, response) != DeserializationError::Ok ||
      !root["ok"].as<bool>() || !root["pending"].as<bool>()) return;

  JsonObjectConst manifest = root["authorization"].as<JsonObjectConst>();
  const String firmwareUrl = root["firmware_url"] | "";
  String updateId, signedUrl, nonce, expectedSha256;
  uint32_t expectedSize = 0;
  if (!jarvisVerifyFirmwareManifest(manifest, updateId, signedUrl, nonce,
      expectedSize, expectedSha256) || firmwareUrl.length() < 20 ||
      !firmwareUrl.startsWith("https://")) {
    Serial.printf("[JARVIS OTA] %s rejected invalid or expired signed manifest\n", DEVICE_ID);
    return;
  }

  Preferences prefs;
  if (!prefs.begin("jarvis-ota", false)) return;
  const String previousNonce = prefs.getString("last_nonce", "");
  prefs.end();
  if (nonce == previousNonce) {
    Serial.printf("[JARVIS OTA] %s rejected replayed nonce\n", DEVICE_ID);
    return;
  }

  if (!jarvisFirmwareClaim(updateId)) {
    Serial.printf("[JARVIS OTA] %s authorization claim failed\n", DEVICE_ID);
    return;
  }
  if (!prefs.begin("jarvis-ota", false)) {
    jarvisFirmwareFail(updateId, "NONCE_STORAGE_UNAVAILABLE", false);
    return;
  }
  prefs.putString("last_nonce", nonce);
  prefs.end();

  if (!jarvisFirmwareReport(updateId, "receiving", "Firmware download started")) {
    jarvisFirmwareFail(updateId, "JARVIS_RECEIVING_STATUS_NOT_RECORDED", false);
    return;
  }
  jarvisFirmwareDownloadAndInstall(updateId, firmwareUrl, expectedSize, expectedSha256);
}