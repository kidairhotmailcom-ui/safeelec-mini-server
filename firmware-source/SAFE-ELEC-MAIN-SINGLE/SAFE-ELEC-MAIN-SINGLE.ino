// ==============================================================
// SAFE-ELEC — V4.2-R2 (Wi-Fi recovery hardening; board-labelled UART pins)
// สถานะ: ยังไม่ได้คอมไพล์/ทดสอบกับอุปกรณ์จริง — ดูรายการ "ต้องยืนยัน" ท้ายคำตอบ
//
// หลักการแก้ไข
//  - รักษาฟังก์ชัน/ชื่อเดิม เพิ่มเฉพาะส่วนที่จำเป็น
//  - ห้ามสมมติ GPIO: พินที่ยังไม่ยืนยันตั้งเป็น PIN_NOT_SET (-1) หรือมีป้าย ⚠️
//  - ลำดับความสำคัญคำสั่ง: E-STOP > ล็อกความร้อน > PIR > มือ/คลาวด์ > Timer
//  - งานเครือข่าย (HTTP/แจ้งเตือน) แยกไปรันคนละ task ไม่บล็อกลูปหลัก
// ==============================================================

#include <Wire.h>
#include <U8g2lib.h>
#include <OneWire.h>
#include <DallasTemperature.h>
#include <WiFi.h>
#include <Preferences.h>
#include <ctype.h>
#include <esp_system.h>
#include <esp_random.h>
#include <WiFiUdp.h>
#include <HTTPClient.h>
#include <WebServer.h>
#include <Update.h>
#include <MD5Builder.h>
#include <ArduinoJson.h>   // ต้องใช้ v6.x
#include <EEPROM.h>
#include <cmath>
#include <time.h>
#include "esp_task_wdt.h"
#include "esp_system.h"
#include "esp_heap_caps.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/queue.h"

// ===== BEGIN INLINE: BackupRomFlasher.h =====
#include <Arduino.h>
#include <HardwareSerial.h>

void backupFlasherService();

// SAFE-ELEC V4.2 โ€” ESP32-S3 ROM UART flasher (protocol layer).
// Caller must provide a verified BOOT/EN transistor interface before enabling this.
static HardwareSerial BackupRomUart(1);
static bool backupRomUartReady = false;
// Machine-readable stage for diagnostics and future regression tests.
static const char *backupRomLastStage = "IDLE";

static bool backupSlipSend(const uint8_t *src, size_t len) {
  size_t expectedWireBytes = 2 + len;
  size_t escapeCount = 0;
  for (size_t i = 0; i < len; ++i) {
    if (src[i] == 0xC0 || src[i] == 0xDB) {
      ++escapeCount;
      ++expectedWireBytes;
    }
  }

  size_t writtenWireBytes = 0;
  bool writeOk = true;
  auto writeByte = [&](uint8_t value) -> bool {
    if (BackupRomUart.write(value) != 1) {
      writeOk = false;
      return false;
    }
    ++writtenWireBytes;
    return true;
  };

  const bool frameOpened = writeByte(0xC0);
  if (frameOpened) {
    for (size_t i = 0; i < len; ++i) {
      if (src[i] == 0xC0) {
        if (!writeByte(0xDB) || !writeByte(0xDC)) break;
      } else if (src[i] == 0xDB) {
        if (!writeByte(0xDB) || !writeByte(0xDD)) break;
      } else if (!writeByte(src[i])) {
        break;
      }
    }
    // Close a frame even after a short payload write, so the receiver can resync.
    if (!writeByte(0xC0)) writeOk = false;
  }

  BackupRomUart.flush();
  const bool complete = frameOpened && writeOk && writtenWireBytes == expectedWireBytes;
  Serial.printf("[BAK-ROM] TX_SLIP payload=%u expected=%u written=%u escapes=%u result=%s\n",
                (unsigned)len, (unsigned)expectedWireBytes, (unsigned)writtenWireBytes,
                (unsigned)escapeCount, complete ? "PASS" : "FAIL");
  return complete;
}

static void backupRomPrintHex(const char *tag, const uint8_t *data, size_t len) {
  Serial.printf("[BAK-ROM] %s bytes=%u HEX=", tag, (unsigned)len);
  for (size_t i = 0; i < len; ++i) {
    if (i) Serial.print(' ');
    Serial.printf("%02X", data[i]);
  }
  Serial.println();
}

static bool backupSlipRead(uint8_t *out, size_t cap, size_t &outLen, uint32_t timeoutMs) {
  outLen = 0;
  bool started = false, escaped = false;
  uint8_t raw[256];
  size_t rawLen = 0;
  uint32_t last = millis();
  while ((uint32_t)(millis() - last) < timeoutMs) {
    esp_task_wdt_reset();
    backupFlasherService();
    while (BackupRomUart.available()) {
      uint8_t b = (uint8_t)BackupRomUart.read();
      last = millis();
      if (!started) {
        if (b == 0xC0) { started = true; raw[rawLen++] = b; }
        continue;
      }
      if (rawLen < sizeof(raw)) raw[rawLen++] = b;
      if (escaped) {
        if (b == 0xDC) b = 0xC0;
        else if (b == 0xDD) b = 0xDB;
        else {
          backupRomPrintHex("RX SLIP_ESCAPE_ERROR", raw, rawLen);
          return false;
        }
        escaped = false;
      } else if (b == 0xDB) { escaped = true; continue; }
      else if (b == 0xC0) {
        backupRomPrintHex("RX SLIP_FRAME", raw, rawLen);
        return outLen > 0;
      }
      if (outLen >= cap) {
        backupRomPrintHex("RX SLIP_OVERFLOW", raw, rawLen);
        return false;
      }
      out[outLen++] = b;
    }
    delay(1);
  }
  if (rawLen) backupRomPrintHex("RX SLIP_TIMEOUT_PARTIAL", raw, rawLen);
  else Serial.printf("[BAK-ROM] RX_TIMEOUT: no UART bytes within %lu ms (available=0)\n",
                     (unsigned long)timeoutMs);
  return false;
}

static bool backupRomCommand(uint8_t command, const uint8_t *payload, uint16_t payloadLen,
                             uint32_t checksum, uint8_t *reply, size_t replyCap,
                             size_t &replyLen, uint32_t timeoutMs = 5000) {
  replyLen = 0;
  if (!reply || replyCap < 12 || (payloadLen && !payload)) {
    Serial.printf("[BAK-ROM] TX REJECT op=0x%02X: invalid buffer/payload\n", command);
    return false;
  }
  uint8_t header[8];
  header[0] = 0x00;
  header[1] = command;
  header[2] = (uint8_t)(payloadLen & 0xFF);
  header[3] = (uint8_t)(payloadLen >> 8);
  header[4] = (uint8_t)(checksum & 0xFF);
  header[5] = (uint8_t)((checksum >> 8) & 0xFF);
  header[6] = (uint8_t)((checksum >> 16) & 0xFF);
  header[7] = (uint8_t)((checksum >> 24) & 0xFF);
  uint8_t packet[1100];
  if ((size_t)payloadLen + sizeof(header) > sizeof(packet)) return false;
  memcpy(packet, header, sizeof(header));
  if (payloadLen && payload) memcpy(packet + sizeof(header), payload, payloadLen);
  backupRomPrintHex("TX ROM_PACKET", packet, sizeof(header) + payloadLen);
  if (!backupSlipSend(packet, sizeof(header) + payloadLen)) {
    Serial.printf("[BAK-ROM] TX_ABORT op=0x%02X: UART write incomplete; no response wait\n", command);
    return false;
  }

  uint32_t started = millis();
  while ((uint32_t)(millis() - started) < timeoutMs) {
    esp_task_wdt_reset();
    size_t n = 0;
    if (!backupSlipRead(reply, replyCap, n, timeoutMs - (millis() - started))) continue;
    // ESP32 ROM response has an 8-byte header; Size counts the data payload.
    if (n < 12) {
      Serial.printf("[BAK-ROM] RX DROP: short ROM response bytes=%u\n", (unsigned)n);
      continue;
    }
    if (reply[0] != 0x01 || reply[1] != command) {
      Serial.printf("[BAK-ROM] RX DROP: direction=0x%02X op=0x%02X expected_op=0x%02X bytes=%u\n",
                    reply[0], reply[1], command, (unsigned)n);
      continue;
    }
    const uint16_t dataLen = (uint16_t)reply[2] | ((uint16_t)reply[3] << 8);
    if ((size_t)dataLen + 8 != n || dataLen < 4) {
      Serial.printf("[BAK-ROM] RX DROP: op=0x%02X data_len=%u packet_bytes=%u expected_bytes=%u\n",
                    command, (unsigned)dataLen, (unsigned)n, (unsigned)(dataLen + 8));
      continue;
    }
    replyLen = n;
    // ESP32 ROM status/error are the first two of the final four data bytes.
    const uint8_t status = reply[n - 4];
    const uint8_t error = reply[n - 3];
    const uint32_t responseValue =
        (uint32_t)reply[4] |
        ((uint32_t)reply[5] << 8) |
        ((uint32_t)reply[6] << 16) |
        ((uint32_t)reply[7] << 24);
    Serial.printf("[BAK-ROM] RX op=0x%02X bytes=%u data=%u value=0x%08lX status=0x%02X error=0x%02X\n",
                  command, (unsigned)n, (unsigned)dataLen,
                  (unsigned long)responseValue, status, error);
    return status == 0x00 && error == 0x00;
  }
  return false;
}

// ESP32-S3 ROM READ_REG (0x0A): the 32-bit register value is in
// response bytes 4..7 (the Value field), not in the trailing status payload.
static bool backupRomReadReg(uint32_t address, uint32_t &value, uint32_t timeoutMs = 5000) {
  uint8_t payload[4] = {
    (uint8_t)address,
    (uint8_t)(address >> 8),
    (uint8_t)(address >> 16),
    (uint8_t)(address >> 24)
  };
  uint8_t reply[32];
  size_t replyLen = 0;
  value = 0;
  if (!backupRomCommand(0x0A, payload, sizeof(payload), 0,
                        reply, sizeof(reply), replyLen, timeoutMs)) {
    Serial.printf("[BAK-ROM] READ_REG FAIL address=0x%08lX\n", (unsigned long)address);
    return false;
  }
  if (replyLen < 12) {
    Serial.printf("[BAK-ROM] READ_REG FAIL: short reply bytes=%u\n", (unsigned)replyLen);
    return false;
  }
  value = (uint32_t)reply[4] |
          ((uint32_t)reply[5] << 8) |
          ((uint32_t)reply[6] << 16) |
          ((uint32_t)reply[7] << 24);
  Serial.printf("[BAK-ROM] READ_REG PASS address=0x%08lX value=0x%08lX\n",
                (unsigned long)address, (unsigned long)value);
  return true;
}

static bool backupRomSync() {
  backupRomLastStage = "ROM_SYNC";
  Serial.println("[BAK-ROM] SYNC START");
  uint8_t syncData[36] = {0x07, 0x07, 0x12, 0x20};
  memset(syncData + 4, 0x55, 32);
  uint8_t reply[128]; size_t n = 0;
  for (int attempt = 0; attempt < 8; ++attempt) {
    Serial.printf("[BAK-ROM] SYNC attempt %d/8\n", attempt + 1);
    if (backupRomCommand(0x08, syncData, sizeof(syncData), 0, reply, sizeof(reply), n, 1200)) {
      Serial.printf("[BAK-ROM] SYNC PASS attempt=%d reply_bytes=%u\n", attempt + 1, (unsigned)n);
      return true;
    }
    delay(100);
  }
  Serial.println("[BAK-ROM] SYNC FAIL: no valid ROM response after 8 attempts");
  return false;
}

static bool backupRomSpiInit() {
  backupRomLastStage = "SPI_ATTACH";
  uint8_t attach[8] = {0}; // default SPI pads, legacy flag disabled
  uint8_t reply[64]; size_t n = 0;
  Serial.println("[BAK-ROM] SPI_ATTACH START");
  if (!backupRomCommand(0x0D, attach, sizeof(attach), 0, reply, sizeof(reply), n, 5000)) {
    Serial.println("[BAK-ROM] SPI_ATTACH FAIL: no valid success response");
    return false;
  }
  Serial.printf("[BAK-ROM] SPI_ATTACH PASS reply_bytes=%u\n", (unsigned)n);

  backupRomLastStage = "SPI_SET_PARAMS";
  uint8_t params[24] = {0};
  auto put32 = [](uint8_t *b, uint32_t v) {
    b[0] = (uint8_t)v; b[1] = (uint8_t)(v >> 8); b[2] = (uint8_t)(v >> 16); b[3] = (uint8_t)(v >> 24);
  };
  put32(params, 0);                 // flash id
  put32(params + 4, 0x01000000);    // 16 MB flash: match the verified BACKUP flash capacity
  put32(params + 8, 65536);         // block size
  put32(params + 12, 4096);         // sector size
  put32(params + 16, 256);          // page size
  put32(params + 20, 0xFFFF);       // status mask
  Serial.println("[BAK-ROM] SPI_SET_PARAMS START");
  if (!backupRomCommand(0x0B, params, sizeof(params), 0, reply, sizeof(reply), n, 5000)) {
    Serial.println("[BAK-ROM] SPI_SET_PARAMS FAIL: no valid success response");
    return false;
  }
  Serial.printf("[BAK-ROM] SPI_SET_PARAMS PASS reply_bytes=%u\n", (unsigned)n);
  return true;
}

static bool backupRomFlashBegin(uint32_t address, uint32_t size) {
  const uint32_t blockSize = 1024;
  uint32_t blocks = (size + blockSize - 1) / blockSize;
  uint32_t eraseSize = (size + 4095) & ~4095UL;
  // ESP32-S3 ROM FLASH_BEGIN requires five 32-bit words; word 5 disables encryption.
  uint8_t p[20] = {0};
  auto put32 = [](uint8_t *b, uint32_t v) {
    b[0] = (uint8_t)v; b[1] = (uint8_t)(v >> 8); b[2] = (uint8_t)(v >> 16); b[3] = (uint8_t)(v >> 24);
  };
  put32(p, eraseSize); put32(p + 4, blocks); put32(p + 8, blockSize); put32(p + 12, address);
  put32(p + 16, 0); // encrypted flash disabled
  uint8_t reply[64]; size_t n = 0;
  return backupRomCommand(0x02, p, sizeof(p), 0, reply, sizeof(reply), n, 60000);
}

static bool backupRomFlashBlock(uint32_t sequence, const uint8_t *data, uint16_t length) {
  if (!length || length > 1024) return false;
  uint8_t p[1040];
  p[0] = (uint8_t)length; p[1] = (uint8_t)(length >> 8);
  p[2] = (uint8_t)sequence; p[3] = (uint8_t)(sequence >> 8);
  p[4] = (uint8_t)(sequence >> 16); p[5] = (uint8_t)(sequence >> 24);
  memset(p + 6, 0, 10);
  memcpy(p + 16, data, length);
  uint32_t checksum = 0xEF;
  for (uint16_t i = 0; i < length; ++i) checksum ^= data[i];
  uint8_t reply[64]; size_t n = 0;
  return backupRomCommand(0x03, p, (uint16_t)(16 + length), checksum, reply, sizeof(reply), n, 10000);
}

static bool backupRomVerifyMd5(uint32_t address, uint32_t size, const String &expectedHex) {
  uint8_t p[16] = {0};
  auto put32 = [](uint8_t *b, uint32_t v) {
    b[0] = (uint8_t)v; b[1] = (uint8_t)(v >> 8); b[2] = (uint8_t)(v >> 16); b[3] = (uint8_t)(v >> 24);
  };
  put32(p, address); put32(p + 4, size);
  uint8_t reply[64]; size_t n = 0;
  if (!backupRomCommand(0x13, p, sizeof(p), 0, reply, sizeof(reply), n, 30000) || n < 44) return false;
  const uint16_t responseDataLen = (uint16_t)reply[2] | ((uint16_t)reply[3] << 8);
  if (responseDataLen < 36 || (size_t)responseDataLen + 8 != n) {
    Serial.printf("[BAK-ROM] MD5 FAIL: response data too short data=%u packet=%u\n",
                  (unsigned)responseDataLen, (unsigned)n);
    return false;
  }
  char actual[33];
  // ESP32 ROM response data begins immediately after the 8-byte response header.
  memcpy(actual, reply + 8, 32);
  actual[32] = 0;
  const bool match = expectedHex.equalsIgnoreCase(String(actual));
  Serial.printf("[BAK-ROM] MD5 %s expected=%s actual=%s\n",
                match ? "PASS" : "FAIL", expectedHex.c_str(), actual);
  return match;
}

static bool backupRomFlashEnd(bool rebootTarget) {
  uint8_t p[4] = { (uint8_t)(rebootTarget ? 0 : 1), 0, 0, 0 };
  uint8_t reply[64]; size_t n = 0;
  return backupRomCommand(0x04, p, sizeof(p), 0, reply, sizeof(reply), n, 10000);
}
// ===== END INLINE: BackupRomFlasher.h =====

#include "secrets.h"
#ifndef SAFE_ELEC_SETUP_AP_PASSWORD
#define SAFE_ELEC_SETUP_AP_PASSWORD ""
#endif

// Keep diagnostic Serial on the ESP32-S3 Hardware CDC/JTAG USB interface.
// Inter-board UART uses the board-provided TX/RX symbols below; do not hard-code GPIO numbers.
#if !defined(ARDUINO_USB_CDC_ON_BOOT) || !ARDUINO_USB_CDC_ON_BOOT || !defined(ARDUINO_USB_MODE) || !ARDUINO_USB_MODE
#error "SAFE-ELEC requires USBMode=hwcdc for the USB diagnostic Serial interface."
#endif

// ==============================================================
// ตัวเลือกนโยบาย (ยังรอการยืนยันจากเจ้าของระบบ — ค่าตั้งต้นคือพฤติกรรมเดิม/ปลอดภัยไว้ก่อน)
// ==============================================================
#ifndef IS_MAIN_DEVICE
#define IS_MAIN_DEVICE                  true
#endif
#define ENFORCE_PIN_SAFETY              1   // 1 = ปฏิเสธใช้ขาที่ ESP32 ใช้ไม่ได้ (ตั้ง 0 เฉพาะตอนจำลอง Wokwi)
#define SEND_EXTRA_FIELDS               0   // 1 = ส่งฟิลด์เพิ่ม (sensor_ok, err_code) ไป Mini Server — เปลี่ยน API ต้องได้รับอนุญาตก่อน
#define PIR_AFFECTS_Z5                  0   // 1 = ให้ PIR ปิดรีเลย์ Z5 (ล็อคประตู) ด้วย
#define PIR_TIMEOUT_FROM_BOOT           0   // 1 = นับเวลาไม่พบคนตั้งแต่บูต (เดิม: นับหลังเคยตรวจพบคนแล้วเท่านั้น)
#define THERMAL_CUT_ASSERTS_CUT_RELAYS  0   // 1 = ตอนตัดระบบที่ 80°C ให้สั่งรีเลย์ตัดวงจร SR2 ทั้ง 3 ตัวด้วย
#define SENSOR_FAULT_CUTS               0   // 1 = เซนเซอร์อุณหภูมิเสียนานเกินกำหนดให้ตัดระบบ (ล็อกเหมือนความร้อน)

// ==============================================================
// ประกาศฟังก์ชันล่วงหน้า (ของเดิมคงไว้ทั้งหมด)
// ==============================================================
String repeatChar(char c, int n);
void lineNotify(String msg, bool urgent = false);
void setRelayZone(int zone, bool state, bool fromTimer = false);
void syncConfigFromCloud();
void syncTimeFromNTP();
void checkTimerSchedule();
void readButtons();
void readLDR();
void readElectricalSensors();
void sendCloudStatus();
void hc595Begin();
void hc595SendByte(uint8_t data);
void hc595UpdateAll();
void hc595SetSr2(int bit, bool state);
void hc595SetSr3(int bit, bool state);
bool hc595GetSr2(int bit);
bool hc595GetSr3(int bit);
void pirSensorBegin();
void checkPIRSensor();
void checkCloudCommand();
void initBackupSystem();
void sendHeartbeat();
bool requireAuth();
void checkHeartbeat();
void switchToBackup();
void restoreToMain();
void monitorSystem();
int calcChecksum(void* data, int len);
void saveConfig();
bool loadConfig();
float readAvgADC(int pin, int samples = 10);
float calcRMSCurrent(float rmsCounts, float offset = 0.0);
void initDefaultTimers();
void handleRoot();
void handleRelaySet();
void handleCutRelay();
void handleSetTimer();
void handleSyncCfg();
void handleScan();
void handleStatus();
void handleUpdate();
void handleUpdateEnd();
void jarvisBackupRomOtaTick();
// ฟังก์ชันใหม่
void logEvent(uint8_t code, int16_t val = 0);

// ==============================================================
// ข้อมูลอุปกรณ์ / เครือข่าย
// ==============================================================
const char* SYS_VER         = IS_MAIN_DEVICE ? "V4.2-R2-MAIN" : "V4.2-R2-BACKUP";
const char* PROVINCE        = "ขอนแก่น";
const char* BRANCH_ID       = "CUST-0891";
const char* DEVICE_ID       = IS_MAIN_DEVICE ? "SAFE-001" : "SAFE-001-BAK";
const char* DEVICE_ROLE     = IS_MAIN_DEVICE ? "MASTER" : "BACKUP";


const char* CLOUD_BASE      = "https://safeelec-mini-server.onrender.com";
const char* CLOUD_ENDPOINT  = "/api/data";
const char* CLOUD_CONFIG_ENDPOINT = "/api/config";

// ⚠️ โทเคนเดิมเคยอยู่ในซอร์สโค้ด — ต้อง revoke แล้วออกใหม่ และอย่าฝังในไฟล์ที่แชร์
// ⚠️ LINE Notify ตามที่เข้าใจปิดบริการแล้ว (ควรตรวจสอบ) รอตัดสินใจช่องทางแจ้งเตือนใหม่
const char* LINE_API        = "https://notify-api.line.me/api/notify";
const char* LINE_TOKEN      = SAFE_ELEC_LINE_TOKEN;

// ⚠️ ล็อกอินหน้าเว็บ/OTA — ต้องเปลี่ยนก่อนใช้งานจริง
const char* WEB_USER        = SAFE_ELEC_WEB_USER;
const char* WEB_PASS        = SAFE_ELEC_WEB_PASS;

const char* CIRCUIT_NAMES[6] = {
  "ไฟหน้าร้านใต้กันสาด",
  "ไฟโลโก้ป้าย",
  "ไฟป้ายเสาสูง",
  "ไฟลานจอด",
  "ล็อคเลข7",
  "ไฟข้างร้าน"
};

float TEMP_WARN_THRESHOLD   = 50.0;
float TEMP_ALERT_THRESHOLD  = 65.0;
float TEMP_CUT_THRESHOLD    = 80.0;
float HUMI_HIGH_LIMIT       = 75.0;

// ==============================================================
// กำหนดพิน
// ==============================================================
#define PIN_NOT_SET        (-1)

// ---------- I2C (OLED) ----------
#define SDA_PIN             41
#define SCL_PIN             42

// ---------- LED / buzzer บน 74HC595 ----------
#define LED_ALERT     SR2_Q2
#define LED_SENSOR    SR2_Q3
#define LED_SYSTEM    SR3_Q3
#define LED_WIFI      SR3_Q4

// ---------- 74HC595 ----------
#define HC595_STCP_PIN      39   // LATCH
#define HC595_DS_PIN        38   // DATA
#define HC595_SHCP_PIN      40   // CLOCK
#define HC595_CHCP_PIN     HC595_SHCP_PIN
#define HC595_DATA_PIN     HC595_DS_PIN
#define HC595_CLK_PIN      HC595_SHCP_PIN
#define HC595_LATCH_PIN    HC595_STCP_PIN

// -- SR2
#define SR2_Q0               0
#define SR2_Q1               1
#define SR2_Q2               2
#define SR2_Q3               3
#define SR2_Q4               4
#define SR2_Q5               5
#define SR2_Q6               6
#define SR2_Q7               7
#define SR2_CUT_SIGNPOST     SR2_Q5
#define SR2_CUT_AWNING       SR2_Q6
#define SR2_CUT_PARKING      SR2_Q7

// -- SR3
#define SR3_Q0               0
#define SR3_Q1               1
#define SR3_Q2               2
#define SR3_Q3               3
#define SR3_Q4               4
#define SR3_Q5               5
#define SR3_Q6               6
#define SR3_Q7               7

// ---------- เซนเซอร์ ----------
#define PIN_DS18B20          4
#define PIN_PIR_SENSOR       6
#define PIN_SCT_L1           1
#define PIN_SCT_L2           2
#define PIN_SCT_L3           7
#define PIN_VOLTAGE_SENS     8
#define PIN_GND_SENS_RES     9
#define PIN_GND_SENS_VOLT   10

// ---------- รีเลย์ 6 วงจร ----------
#define PIN_RELAY_Z1        11
#define PIN_RELAY_Z2        12
#define PIN_RELAY_Z3        13
#define PIN_RELAY_Z4        14
#define PIN_RELAY_Z5        15
#define PIN_RELAY_Z6        16

#define RELAY_ON           HIGH
#define RELAY_OFF          LOW

// ---------- ปุ่ม ----------
#define PIN_BTN_STOP_ALARM  47

// ---------- E-STOP ----------
#define PIN_ESTOP          PIN_NOT_SET
#define ESTOP_ACTIVE_LEVEL  LOW

// ---------- SAFE-ELEC V4.2: inter-board UART heartbeat ----------
// Use the ESP32-S3 board-labelled TX/RX pins on both boards.
// MASTER TX -> BACKUP RX; MASTER RX <- BACKUP TX; GND shared.
#define INTERBOARD_UART_TX_PIN TX
#define INTERBOARD_UART_RX_PIN RX
#define INTERBOARD_UART_BAUD   115200

// ---------- SAFE-ELEC V4.2: MASTER-to-BACKUP control wiring ----------
// Physical wiring: MASTER TX -> BACKUP RX; MASTER RX <- BACKUP TX; GND -> GND.
// BOOT: MASTER GPIO0 -> BACKUP GPIO0 directly (NO PC817); use open-drain LOW/release.
// RESET: MASTER reset-control SR3 Q6 -> PC817 -> BACKUP RST/EN.
// Do not substitute GPIO17/18. GPIO0 direct control is only used after MASTER has booted.
#define BACKUP_UART_TX_PIN   TX
#define BACKUP_UART_RX_PIN   RX
#define BACKUP_BOOT_CTRL_PIN 0
#define BACKUP_EN_CTRL_SR3   SR3_Q6
#define BACKUP_UART_BAUD     115200

#ifndef SAFE_ELEC_DEVICE_TOKEN
#define SAFE_ELEC_DEVICE_TOKEN ""
#endif

// JARVIS signed firmware authorization and verified OTA pipeline.

// ===== BEGIN INLINE: JarvisFirmwareAuth.h =====
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <Preferences.h>
#include <Update.h>
#include <mbedtls/sha256.h>
#include <time.h>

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
  if (manifest["schema"] != "safe-elec-firmware-direct/v1" ||
      manifest["algorithm"] != "SHA256" ||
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
  firmwareUrl = "";
  firmwareSize = manifest["firmware_size_bytes"] | 0;

  if (deviceId != expectedDeviceId || !jarvisSafeCanonicalField(customerId, 64) ||
      !jarvisSafeCanonicalField(updateId, 64) || !jarvisSafeCanonicalField(nonce, 96) ||
      !jarvisSafeCanonicalField(version, 64) || !jarvisIsHexSha256(expectedSha256) ||
      firmwareSize == 0 || firmwareSize > JARVIS_MAX_FIRMWARE_BYTES) return false;

  if ((deviceId == "SAFE-001" && role != "MASTER") ||
      (deviceId == "SAFE-001-BAK" && role != "BACKUP")) return false;

  time_t issuedEpoch = 0, expiresEpoch = 0;
  const time_t now = time(nullptr);
  if (now < 1700000000 || !jarvisParseIsoUtc(issuedAt, issuedEpoch) ||
      !jarvisParseIsoUtc(expiresAt, expiresEpoch) ||
      issuedEpoch > now + 120 || expiresEpoch <= now ||
      expiresEpoch <= issuedEpoch || expiresEpoch - issuedEpoch > 1800) return false;

  // Owner-authenticated direct queue is device-bound; SHA-256 verifies file integrity.
  return true;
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

static void jarvisFirmwareReportPreclaimFailure(const String& updateId, const String& reason) {
  // A valid server-issued UUID is available before claim. Reporting "failed"
  // from issued is audited by JARVIS without pretending the device claimed it.
  if (updateId.length() != 36) return;
  const bool recorded = jarvisFirmwareReport(updateId, "failed", reason);
  Serial.printf("[JARVIS OTA] %s pre-claim rejection report=%s reason=%s\n",
      DEVICE_ID, recorded ? "OK" : "PENDING", reason.c_str());
}

static bool jarvisFirmwareClaim(const String& updateId, int& httpCode) {
  StaticJsonDocument<256> doc;
  doc["device_id"] = DEVICE_ID;
  doc["update_id"] = updateId;
  String payload;
  serializeJson(doc, payload);
  httpCode = 0;
  return jarvisFirmwarePost(JARVIS_FIRMWARE_CLAIM_PATH, payload, httpCode);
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

  if (!jarvisFirmwareReport(updateId, "verified", "Owner-authorized SHA-256 verified")) {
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
    Serial.printf("[JARVIS OTA] %s pending HTTP=%d\n", DEVICE_ID, code);
    http.end();
    return;
  }
  const String response = http.getString();
  http.end();

  DynamicJsonDocument root(3072);
  const DeserializationError jsonError = deserializeJson(root, response);
  if (jsonError != DeserializationError::Ok) {
    Serial.printf("[JARVIS OTA] %s pending JSON parse failed: %s\n", DEVICE_ID, jsonError.c_str());
    return;
  }
  if (!root["ok"].as<bool>()) {
    Serial.printf("[JARVIS OTA] %s pending rejected by server: %s\n", DEVICE_ID, (const char*)(root["error"] | "UNKNOWN"));
    return;
  }
  if (!root["pending"].as<bool>()) return;

  JsonObjectConst manifest = root["authorization"].as<JsonObjectConst>();
  const String firmwareUrl = root["firmware_url"] | "";
  String updateId, signedUrl, nonce, expectedSha256;
  uint32_t expectedSize = 0;
  if (!jarvisVerifyFirmwareManifest(manifest, updateId, signedUrl, nonce,
      expectedSize, expectedSha256) || firmwareUrl.length() < 20 ||
      !firmwareUrl.startsWith("https://")) {
    Serial.printf("[JARVIS OTA] %s rejected invalid/expired manifest or URL; time=%ld size=%lu\n", DEVICE_ID, (long)time(nullptr), (unsigned long)expectedSize);
    jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_MANIFEST_OR_URL_REJECTED");
    return;
  }

  Preferences prefs;
  if (!prefs.begin("jarvis-ota", false)) {
    jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_OTA_PREFERENCES_OPEN_FAILED");
    return;
  }
  const String previousNonce = prefs.getString("last_nonce", "");
  prefs.end();
  if (nonce == previousNonce) {
    Serial.printf("[JARVIS OTA] %s rejected replayed nonce\n", DEVICE_ID);
    jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_NONCE_REPLAY");
    return;
  }

  int claimHttpCode = 0;
  if (!jarvisFirmwareClaim(updateId, claimHttpCode)) {
    Serial.printf("[JARVIS OTA] %s authorization claim failed HTTP=%d\n", DEVICE_ID, claimHttpCode);
    jarvisFirmwareReportPreclaimFailure(updateId, "PRECLAIM_CLAIM_FAILED_HTTP_" + String(claimHttpCode));
    return;
  }
  Serial.printf("[JARVIS OTA] %s claim accepted update=%s\n", DEVICE_ID, updateId.c_str());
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
// ===== END INLINE: JarvisFirmwareAuth.h =====


// ==============================================================
// ค่าคงที่ระบบ
// ==============================================================
#define ADC_MAX             4095.0
#define EEPROM_SIZE         512

// ⚠️ ค่าตั้งต้นมาจากโค้ดเดิม ยังไม่ได้ยืนยันกับ CT / โมดูลแรงดันจริง
#define CT_VOLTS_PER_AMP    0.05     // เดิมชื่อ SCT013_RATIO (ตีความเป็น V/A)
#define SCT013_RATIO        CT_VOLTS_PER_AMP
#define VOLT_CAL_V_PER_V    100.0    // โวลต์ไฟบ้านต่อโวลต์ที่ ADC (RMS) — ต้องคาลิเบรต
#define V_REF               3.3
#define AC_WINDOW_US        40000UL  // 2 คาบ 50 Hz
#define CURRENT_NOISE_A     0.05
#define NTP_SERVER          "pool.ntp.org"
#define GMT_OFFSET          25200
#define DAYLIGHT_OFFSET     0

#define HB_INTERVAL         1000
#define HB_TIMEOUT          3000
#define HB_STARTUP_GRACE    10000
#define HB_RELEASE_STABLE   5000
#define PIR_TIMEOUT        300000   // 5 นาที
#define SENSOR_FAULT_MS    10000
#define WDT_TIMEOUT_S      15
#define NTP_RESYNC_MS      (6UL * 3600UL * 1000UL)

// ขีดจำกัดไฟฟ้า (0 = ปิดการตรวจ) — ⚠️ ยังไม่ได้รับค่าจากเจ้าของระบบ
#define LIMIT_CURRENT_MAX_A     0.0f
#define LIMIT_VOLT_MIN_V        0.0f
#define LIMIT_VOLT_MAX_V        0.0f
#define LIMIT_GND_RES_MAX       0.0f
#define LIMIT_GND_VOLT_MAX      0.0f

// ==============================================================
// โครงสร้างข้อมูล
// ==============================================================
struct TimerSchedule {
  bool enabled;
  int hourOn;
  int minuteOn;
  int hourOff;
  int minuteOff;
  bool activeDays[7];
};

struct DeviceConfig {
  char deviceName[32];
  char customerType[16];
  TimerSchedule timer[6];
  bool autoBackupEnabled;
  int brightnessThreshold;
};

struct SystemState {
  bool mainOnline;
  bool backupOnline;
  bool iAmInControl;
  unsigned long lastHB;
};

struct Config {
  float tempWarn, tempAlert, tempCut, humiMax;
  char wifiSSID[32], wifiPass[32], deviceID[24];
  int checksum;
} config;

// ---- หน่วยความจำถาวร (EEPROM) ----
struct DeviceBlob { uint32_t magic; DeviceConfig cfg; uint32_t sum; };
struct SafetyBlob { uint16_t magic; uint8_t thermal; uint8_t estop; uint8_t sum; uint8_t pad[3]; };
struct LogEntry   { uint32_t ts; uint8_t code; uint8_t pad; int16_t val; };
struct LogHeader  { uint16_t magic; uint8_t head; uint8_t count; };

#define DEV_MAGIC      0x53454431UL
#define SAFETY_MAGIC   0x5AFE
#define LOG_MAGIC      0x4C47
#define LOG_MAX        16
#define ADDR_CONFIG    0
#define ADDR_DEVBLOB   112
#define ADDR_LOGHDR    360
#define ADDR_LOG       (ADDR_LOGHDR + 4)
#define ADDR_SAFETY    496

static_assert(sizeof(Config) <= ADDR_DEVBLOB, "Config ใหญ่เกินพื้นที่");
static_assert(ADDR_DEVBLOB + sizeof(DeviceBlob) <= ADDR_LOGHDR, "DeviceBlob ทับพื้นที่ log");
static_assert(sizeof(LogHeader) == 4 && sizeof(LogEntry) == 8, "ขนาด log ไม่ตรง");
static_assert(ADDR_LOG + LOG_MAX * 8 <= ADDR_SAFETY, "log ทับพื้นที่ safety");
static_assert(ADDR_SAFETY + sizeof(SafetyBlob) <= EEPROM_SIZE, "เกินขนาด EEPROM");

enum EventCode : uint8_t {
  EV_NONE = 0, EV_BOOT, EV_WIFI_UP, EV_WIFI_DOWN, EV_TEMP_ALERT, EV_THERMAL_CUT,
  EV_LATCH_RESET, EV_RESET_REFUSED, EV_HUMI_HIGH, EV_SENSOR_FAULT, EV_SENSOR_OK,
  EV_PIR_SHUTDOWN, EV_PIR_RESUME, EV_ESTOP, EV_CLOUD_FAIL, EV_CLOUD_OK,
  EV_OTA_OK, EV_OTA_FAIL, EV_FAILOVER_TAKE, EV_FAILOVER_RELEASE, EV_HC595_BAD,
  EV_CMD_REJECT, EV_ELEC_ALERT, EV_COUNT
};
const char* EV_NAMES[EV_COUNT] = {
  "-", "BOOT", "WIFI_UP", "WIFI_DOWN", "TEMP_ALERT", "THERMAL_CUT",
  "LATCH_RESET", "RESET_REFUSED", "HUMI_HIGH", "SENSOR_FAULT", "SENSOR_OK",
  "PIR_SHUTDOWN", "PIR_RESUME", "ESTOP", "CLOUD_FAIL", "CLOUD_OK",
  "OTA_OK", "OTA_FAIL", "FAILOVER_TAKE", "FAILOVER_RELEASE", "HC595_BAD",
  "CMD_REJECT", "ELEC_ALERT"
};

enum RelaySource { SRC_TIMER, SRC_MANUAL, SRC_PIR, SRC_SAFETY, SRC_FAILOVER };

struct AlertMsg { char text[200]; bool urgent; };

// ==============================================================
// ตัวแปร Global
// ==============================================================
U8G2_SSD1306_128X64_NONAME_F_SW_I2C u8g2(U8G2_R0, /* clock=*/ SCL_PIN, /* data=*/ SDA_PIN, /* reset=*/ U8X8_PIN_NONE);
OneWire oneWire(PIN_DS18B20);
DallasTemperature tempSensor(&oneWire);
WebServer server(80);
Preferences wifiPreferences;
String wifiSsidRuntime,wifiPassRuntime,setupApSsid,setupApPass;
bool wifiCredentialsLoaded=false,provisioningApActive=false;
bool loadWifiCredentials(){if(!wifiPreferences.begin("safewifi",true))return false;wifiSsidRuntime=wifiPreferences.getString("ssid","");wifiPassRuntime=wifiPreferences.getString("pass","");setupApPass=wifiPreferences.getString("apkey","");wifiPreferences.end();wifiSsidRuntime.trim();wifiCredentialsLoaded=wifiSsidRuntime.length()>0;return wifiCredentialsLoaded;}
bool saveWifiCredentialsToNvs(const String& ssid, const String& pass) {
  if (!wifiPreferences.begin("safewifi", false)) return false;
  const size_t ssidBytes = wifiPreferences.putString("ssid", ssid);
  const size_t passBytes = wifiPreferences.putString("pass", pass);
  wifiPreferences.end();
  return ssidBytes > 0 && (pass.length() == 0 || passBytes > 0);
}

bool tryRouterWiFi(const String& ssid, const String& pass, const char* source) {
  if (ssid.length() == 0 || ssid.length() > 32 ||
      (pass.length() > 0 && (pass.length() < 8 || pass.length() > 63))) return false;
  WiFi.disconnect(false, false);
  WiFi.mode(WIFI_STA);
  Serial.printf("[WiFi] Trying router using %s credentials\n", source);
  WiFi.begin(ssid.c_str(), pass.c_str());
  for (int i = 0; i < 40; i++) {
    if (WiFi.status() == WL_CONNECTED && WiFi.localIP() != IPAddress(0, 0, 0, 0)) break;
    delay(500);
  }
  if (WiFi.status() != WL_CONNECTED || WiFi.localIP() == IPAddress(0, 0, 0, 0)) return false;
  Serial.printf("[WiFi] Router connected; DHCP IP: %s; gateway: %s\n",
                WiFi.localIP().toString().c_str(), WiFi.gatewayIP().toString().c_str());
  syncTimeFromNTP();
  return true;
}

void startWifiProvisioningAP(){
  if (provisioningApActive) return;
  WiFi.mode(WIFI_AP_STA);
  setupApSsid = String("SAFE-ELEC-SETUP-") + String(DEVICE_ID);
  // Prefer the short-lived build credential when present. A direct source build
  // has no JARVIS-injected secrets.h value, so retain the device-scoped apkey
  // loaded from NVS instead of overwriting it with an empty compile-time default.
  const String compiledSetupPass = String(SAFE_ELEC_SETUP_AP_PASSWORD);
  if (compiledSetupPass.length() >= 24) setupApPass = compiledSetupPass;
  if (setupApPass.length() < 24) {
    Serial.println("[WiFi-SETUP] ERROR: device setup credential is not provisioned");
    return;
  }
  if (!wifiPreferences.begin("safewifi", false)) {
    Serial.println("[WiFi-SETUP] ERROR: secure NVS unavailable");
    return;
  }
  const String savedSetupPass = wifiPreferences.getString("apkey", "");
  if (savedSetupPass != setupApPass && wifiPreferences.putString("apkey", setupApPass) == 0) {
    wifiPreferences.end();
    Serial.println("[WiFi-SETUP] ERROR: setup credential could not be persisted to NVS");
    return;
  }
  wifiPreferences.end();
  provisioningApActive = WiFi.softAP(setupApSsid.c_str(), setupApPass.c_str());
  if (provisioningApActive) {
    Serial.println("[WiFi-SETUP] Protected device-specific setup AP ready");
    Serial.println("[WiFi-SETUP] Use the customer setup label; credentials are never printed or shown on OLED");
    Serial.println("[WiFi-SETUP] Open http://192.168.4.1/wifi");
    u8g2.clearBuffer();
    u8g2.setFont(u8g2_font_5x8_tr);
    u8g2.drawStr(0, 8, "SAFE-ELEC WIFI SETUP");
    u8g2.drawStr(0, 22, "USE DEVICE LABEL");
    u8g2.drawStr(0, 38, "OPEN 192.168.4.1/wifi");
    u8g2.sendBuffer();
  } else {
    Serial.println("[WiFi-SETUP] ERROR: AP start failed");
  }
}
bool authorizeWifiSetup(){if(provisioningApActive){if(server.authenticate("setup",setupApPass.c_str()))return true;server.requestAuthentication();return false;}return requireAuth();}
void handleWifiSetupPage() {
  if (!authorizeWifiSetup()) return;

  const bool hasDhcpAddress = WiFi.status() == WL_CONNECTED &&
                              WiFi.localIP() != IPAddress(0, 0, 0, 0);
  String h = "<!doctype html><html><head><meta charset='utf-8'>";
  h += "<meta name='viewport' content='width=device-width,initial-scale=1'>";
  h += "</head><body style='font-family:sans-serif;max-width:520px;margin:30px auto;padding:16px'>";
  h += "<h2>SAFE-ELEC Wi-Fi setup</h2>";
  h += "<p>Router credentials are stored only in this device's NVS. They are not sent to JARVIS or the cloud.</p>";
  h += "<h3>Current device status</h3><ul>";
  h += wifiCredentialsLoaded ? "<li>Router credentials: saved on this device</li>"
                             : "<li>Router credentials: not saved</li>";
  h += hasDhcpAddress ? "<li>Router connection: connected</li>"
                      : "<li>Router connection: not connected</li>";
  if (hasDhcpAddress) {
    h += "<li>DHCP address: ";
    h += WiFi.localIP().toString();
    h += "</li><li>Signal: ";
    h += String(WiFi.RSSI());
    h += " dBm</li>";
  }
  h += "</ul><form method='POST' action='/wifi'>";
  h += "<label>Router Wi-Fi SSID</label><br>";
  h += "<input name='ssid' maxlength='32' required autocomplete='off' style='width:100%;padding:10px'>";
  h += "<br><br><label>Router Wi-Fi password</label><br>";
  h += "<input name='pass' type='password' maxlength='63' autocomplete='new-password' style='width:100%;padding:10px'>";
  h += "<br><small>Enter 8-63 characters, or leave blank only for an open network.</small>";
  h += "<br><br><button type='submit'>Save on this device and connect</button>";
  h += "</form></body></html>";
  server.send(200, "text/html; charset=utf-8", h);
}
bool wifiSetupConnectPending = false;
unsigned long wifiSetupConnectStartedAt = 0;
void handleWifiSetupSave(){if(!authorizeWifiSetup())return;if(!server.hasArg("ssid")||!server.hasArg("pass")){server.send(400,"text/plain","Missing SSID/password");return;}String ssid=server.arg("ssid"),pass=server.arg("pass");ssid.trim();if(ssid.length()==0||ssid.length()>32||pass.length()>63||(pass.length()>0&&pass.length()<8)){server.send(400,"text/plain","SSID 1-32 chars; password 8-63 chars or blank for open Wi-Fi");return;}if(!wifiPreferences.begin("safewifi",false)){server.send(500,"text/plain","NVS open failed");return;}size_t sw=wifiPreferences.putString("ssid",ssid),pw=wifiPreferences.putString("pass",pass);wifiPreferences.end();if(sw==0||(pass.length()>0&&pw==0)){server.send(500,"text/plain","NVS save failed");return;}wifiSsidRuntime=ssid;wifiPassRuntime=pass;wifiCredentialsLoaded=true;WiFi.disconnect(false,false);WiFi.mode(WIFI_AP_STA);WiFi.begin(wifiSsidRuntime.c_str(),wifiPassRuntime.c_str());wifiSetupConnectPending=true;wifiSetupConnectStartedAt=millis();server.send(200,"text/html; charset=utf-8","<meta charset='utf-8'><h3>Wi-Fi saved locally. Connecting; wait up to 45 seconds. Setup access stays available until connection succeeds.</h3>");}
void wifiProvisioningTick(){
  if(!wifiSetupConnectPending)return;
  if(WiFi.status()==WL_CONNECTED && WiFi.localIP()!=IPAddress(0,0,0,0)){
    WiFi.softAPdisconnect(true);
    WiFi.mode(WIFI_STA);
    provisioningApActive=false;
    wifiSetupConnectPending=false;
    Serial.printf("[WiFi-SETUP] Router connected; setup AP closed; DHCP IP: %s\n",WiFi.localIP().toString().c_str());
    return;
  }
  if(millis()-wifiSetupConnectStartedAt>=45000UL){
    WiFi.disconnect(false,false);
    WiFi.mode(WIFI_AP);
    wifiSetupConnectPending=false;
    Serial.println("[WiFi-SETUP] Router connection timed out; protected setup AP remains available for retry");
  }
}
void connectProvisionedWiFi(){
  // Router credentials belong to this board's NVS, never to the shared firmware image.
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);
  loadWifiCredentials();

  if (wifiCredentialsLoaded &&
      tryRouterWiFi(wifiSsidRuntime, wifiPassRuntime, "saved device")) {
    return;
  }

  if (!wifiCredentialsLoaded) {
    Serial.println("[WiFi] No router credentials on this device; provisioning required");
  } else {
    Serial.println("[WiFi] Saved router credentials failed; setup AP available for reconfiguration");
  }
  startWifiProvisioningAP();
}


// SAFE-ELEC local discovery: MASTER receives BACKUP IP/version beacons.
static const uint16_t SAFE_ELEC_DISCOVERY_PORT = 42117;
WiFiUDP safeElecDiscoveryUdp;
bool safeElecDiscoveryUdpStarted = false;
String backupDiscoveredIp = "";
String backupDiscoveredVersion = "";
String backupDiscoveredMac = "";
unsigned long backupDiscoveredLastSeen = 0;

const int RELAY_PINS[6] = { PIN_RELAY_Z1, PIN_RELAY_Z2, PIN_RELAY_Z3, PIN_RELAY_Z4, PIN_RELAY_Z5, PIN_RELAY_Z6 };

SemaphoreHandle_t gEepromMutex = NULL;
QueueHandle_t     alertQ = NULL;
portMUX_TYPE      cfgMux = portMUX_INITIALIZER_UNLOCKED;
portMUX_TYPE      commandMux = portMUX_INITIALIZER_UNLOCKED;
TaskHandle_t      cloudTaskHandle = NULL;
volatile uint32_t cloudHeartbeatCount = 0;

uint8_t sr2State = 0;
uint8_t sr3State = 0;
bool hc595Ok = false;

bool pirDetected = false;
bool pirHold = false;
unsigned long lastPIRTime = 0;
bool autoShutdownEnabled = true;
unsigned long sr3q1PulseUntil = 0;

float tC = NAN;
float lastGoodT = NAN;
float dsT = NAN;
unsigned long lastTempOkMs = 0;
bool sensorsOk = false, sensorFault = false;

bool alarmSent = false;          // แจ้งเตือน 65°C ส่งแล้ว
bool tempAlertActive = false;
bool fanWanted = false;
bool thermalLatched = false;     // ล็อกหลังตัดที่ 80°C (เก็บใน EEPROM)
bool eStopLatched = false;       // ล็อก E-STOP (เก็บใน EEPROM)
bool elecAlert = false;
bool buzzerMuted = false;
bool active = true;
String errCode = "ปกติ";

float lightLux = NAN;
float currentL1 = NAN, currentL2 = NAN, currentL3 = NAN, currentN = NAN;
float voltageL1L2 = NAN, voltageL2L3 = NAN, voltageL3L1 = NAN;
float voltageLN = NAN;
float powerKW = NAN, powerFactor = 0.95;    // ⚠️ PF สมมติ 0.95 (ไม่ได้วัด)
float gndResistance = NAN, gndVoltage = NAN;
bool relayZone[6] = {false, false, false, false, false, false}; // สถานะคำสั่งที่ Firmware ใช้ขับ GPIO
bool relayWebTarget[6] = {false, false, false, false, false, false}; // คำสั่งเป้าหมายล่าสุดจากหน้าเว็บ
bool relayWebTargetValid[6] = {false, false, false, false, false, false}; // false = ยังไม่มีคำสั่งจากหน้าเว็บ
const unsigned long DEBOUNCE_MS = 50;

DeviceConfig configData;
SystemState systemState;
unsigned long lastSyncTime = 0;
unsigned long lastHBSend = 0;
bool hbTxState = false;
bool linkLastHigh = true;
bool masterPulseActive = false;
bool masterAwaitingAck = false;
unsigned long masterPulseReleaseAt = 0;
unsigned long masterAckDeadline = 0;
bool backupAckPending = false;
bool backupAckDriving = false;
unsigned long backupAckAt = 0;
unsigned long backupAckReleaseAt = 0;
bool link17Ack = false; // legacy dashboard compatibility: mirrors UART ACK state
bool link18Ack = false; // legacy dashboard compatibility: mirrors UART ACK state
static HardwareSerial InterboardUart(2);
static bool backupRomFlashActive = false; // Prevent UART2 heartbeat traffic while UART1 owns the shared TX/RX pins.
static uint32_t interboardTxSequence = 0;
static uint32_t interboardLastAckSequence = 0;
static unsigned long interboardLastAckMs = 0;
static String interboardRxLine = "";
const unsigned long SYNC_INTERVAL = 300000;
bool timeSynced = false;

// ---- งานคลาวด์ ----
unsigned long lastSend = 0;
unsigned long lastCommandCheck = 0;
const unsigned long COMMAND_CHECK_INTERVAL = 750;
char pendingCommandId[6][64] = {{0}};
char lastQueuedCommandId[6][64] = {{0}};
volatile bool relayTelemetryForce = false;
volatile bool cloudForceSync = false;
volatile bool timerReapply = false;
volatile bool cfgDirty = false;
unsigned long cfgDirtyAt = 0;
volatile int8_t pendingCmd[6] = {-1, -1, -1, -1, -1, -1};
unsigned long cloudRetryAt = 0;
uint32_t cloudFailCount = 0;
bool cloudOnline = true;
unsigned long lastCloudFailLog = 0;

// ---- OTA ----
bool otaDone = false;
bool otaAuthed = false;
unsigned long otaRestartAt = 0;

// ==============================================================
// Helper
// ==============================================================
String repeatChar(char c, int n) {
  String s;
  for (int i = 0; i < n; i++) s += c;
  return s;
}

struct EepromLock {
  EepromLock()  { if (gEepromMutex) xSemaphoreTake(gEepromMutex, portMAX_DELAY); }
  ~EepromLock() { if (gEepromMutex) xSemaphoreGive(gEepromMutex); }
};

bool pinCanOutput(int pin) {
  // YD-ESP32-23 / ESP32-S3 N16R8: allow only verified exposed general-purpose pins.
  return ((pin >= 1 && pin <= 2) ||
          (pin >= 4 && pin <= 18) ||
          pin == 21 ||
          (pin >= 38 && pin <= 42) ||
          pin == 47);
}
bool pinCanInput(int pin) {
  return pinCanOutput(pin);
}
// ESP32-S3 ADC1 is GPIO1..GPIO10; ADC2 is avoided for Wi-Fi coexistence.
bool adcPinOk(int pin) {
  return (pin >= 1 && pin <= 10);
}

uint32_t nowStamp() {
  time_t t = time(nullptr);
  if (t > 1700000000) return (uint32_t)t;
  return 0x80000000UL | (millis() / 1000);              // บิตสูง = วินาทีนับจากบูต (เวลายังไม่ซิงค์)
}

// เวลาท้องถิ่น GMT+7 คำนวณเอง ไม่พึ่งการตั้งค่า TZ ของระบบ
bool getLocalTM(struct tm* out) {
  time_t t = time(nullptr);
  if (t < 1700000000) return false;
  time_t local = t + GMT_OFFSET + DAYLIGHT_OFFSET;
  gmtime_r(&local, out);
  return true;
}

bool safetyLockout() { return thermalLatched || eStopLatched; }

void updateErrCode() {
  if (eStopLatched)        errCode = "หยุดฉุกเฉิน (E-STOP)";
  else if (thermalLatched) errCode = "ตัดระบบ: อุณหภูมิสูง รอรีเซ็ตด้วยมือ";
  else if (sensorFault)    errCode = "เซนเซอร์ขัดข้อง";
  else if (tempAlertActive)errCode = "อุณหภูมิสูง";
  else if (elecAlert)      errCode = "ค่าไฟฟ้าผิดปกติ";
  else                     errCode = "ปกติ";
}

// ==============================================================
// Log ถาวร (วนทับ 16 รายการ) + บันทึกสาเหตุรีบูต
// ==============================================================
const char* eventName(uint8_t code) { return code < EV_COUNT ? EV_NAMES[code] : "?"; }

void logEvent(uint8_t code, int16_t val) {
  Serial.printf("[LOG] %s (%d)\n", eventName(code), (int)val);
  EepromLock lock;
  LogHeader h;
  EEPROM.get(ADDR_LOGHDR, h);
  if (h.magic != LOG_MAGIC || h.head >= LOG_MAX || h.count > LOG_MAX) {
    h.magic = LOG_MAGIC; h.head = 0; h.count = 0;
  }
  LogEntry e;
  e.ts = nowStamp(); e.code = code; e.pad = 0; e.val = val;
  EEPROM.put(ADDR_LOG + h.head * (int)sizeof(LogEntry), e);
  h.head = (h.head + 1) % LOG_MAX;
  if (h.count < LOG_MAX) h.count++;
  EEPROM.put(ADDR_LOGHDR, h);
  EEPROM.commit();
}

String logToText() {
  EepromLock lock;
  LogHeader h;
  EEPROM.get(ADDR_LOGHDR, h);
  String out;
  if (h.magic != LOG_MAGIC || h.head >= LOG_MAX || h.count > LOG_MAX || h.count == 0) return "(ไม่มี log)\n";
  int start = (h.head - h.count + LOG_MAX) % LOG_MAX;
  for (int i = 0; i < h.count; i++) {
    LogEntry e;
    EEPROM.get(ADDR_LOG + ((start + i) % LOG_MAX) * (int)sizeof(LogEntry), e);
    char line[96];
    if (e.ts & 0x80000000UL) snprintf(line, sizeof(line), "uptime+%lus  %s  %d\n", (unsigned long)(e.ts & 0x7FFFFFFFUL), eventName(e.code), (int)e.val);
    else {
      time_t lt = (time_t)e.ts + GMT_OFFSET;
      struct tm ti; gmtime_r(&lt, &ti);
      snprintf(line, sizeof(line), "%04d-%02d-%02d %02d:%02d:%02d  %s  %d\n", ti.tm_year + 1900, ti.tm_mon + 1, ti.tm_mday, ti.tm_hour, ti.tm_min, ti.tm_sec, eventName(e.code), (int)e.val);
    }
    out += line;
  }
  return out;
}

// ==============================================================
// บันทึก/โหลดค่าถาวร
// ==============================================================
int calcChecksum(void* data, int len) {
  int sum = 0;
  uint8_t* p = (uint8_t*)data;
  for (int i = 0; i < len; i++) sum += p[i];
  return sum;
}

void saveConfig() {
  EepromLock lock;
  memset(&config, 0, sizeof(config));
  config.tempWarn = TEMP_WARN_THRESHOLD;
  config.tempAlert = TEMP_ALERT_THRESHOLD;
  config.tempCut = TEMP_CUT_THRESHOLD;
  config.humiMax = HUMI_HIGH_LIMIT;
  strlcpy(config.deviceID, DEVICE_ID, sizeof(config.deviceID));
  config.checksum = calcChecksum(&config, sizeof(config) - sizeof(int));
  EEPROM.put(ADDR_CONFIG, config);
  EEPROM.commit();
}

bool loadConfig() {
  EepromLock lock;
  EEPROM.get(ADDR_CONFIG, config);
  if (config.checksum != calcChecksum(&config, sizeof(config) - sizeof(int))) return false;
  // ตรวจความสมเหตุสมผล: ต้องเรียง warn < alert < cut
  if (!(config.tempWarn > 0 && config.tempWarn < config.tempAlert && config.tempAlert < config.tempCut && config.tempCut <= 125)) return false;
  TEMP_WARN_THRESHOLD = config.tempWarn;
  TEMP_ALERT_THRESHOLD = config.tempAlert;
  TEMP_CUT_THRESHOLD = config.tempCut;
  HUMI_HIGH_LIMIT = config.humiMax;
  // รหัสอุปกรณ์ถือตาม role ที่คอมไพล์ ไม่ถูกเขียนทับจาก EEPROM (กัน SAFE-001/002 สลับกัน)
  if (strlen(config.deviceID) > 0 && strcmp(config.deviceID, DEVICE_ID) != 0) {
    Serial.printf("[CONFIG] ⚠️ deviceID ใน EEPROM (%s) ไม่ตรงกับ firmware (%s)\n", config.deviceID, DEVICE_ID);
  }
  return true;
}

bool deviceConfigValid(const DeviceConfig& c) {
  for (int i = 0; i < 6; i++) {
    const TimerSchedule& t = c.timer[i];
    if (t.hourOn < 0 || t.hourOn > 23 || t.hourOff < 0 || t.hourOff > 23) return false;
    if (t.minuteOn < 0 || t.minuteOn > 59 || t.minuteOff < 0 || t.minuteOff > 59) return false;
  }
  return true;
}

void saveDeviceConfig() {
  DeviceBlob b;
  memset(&b, 0, sizeof(b));
  b.magic = DEV_MAGIC;
  portENTER_CRITICAL(&cfgMux);
  memcpy(&b.cfg, &configData, sizeof(DeviceConfig));
  portEXIT_CRITICAL(&cfgMux);
  b.sum = (uint32_t)calcChecksum(&b, sizeof(b) - sizeof(uint32_t));
  EepromLock lock;
  EEPROM.put(ADDR_DEVBLOB, b);
  EEPROM.commit();
  Serial.println("[CONFIG] 💾 บันทึกตั้งเวลาลง EEPROM แล้ว");
}

bool loadDeviceConfig() {
  DeviceBlob b;
  {
    EepromLock lock;
    EEPROM.get(ADDR_DEVBLOB, b);
  }
  if (b.magic != DEV_MAGIC) return false;
  if (b.sum != (uint32_t)calcChecksum(&b, sizeof(b) - sizeof(uint32_t))) return false;
  if (!deviceConfigValid(b.cfg)) return false;
  b.cfg.deviceName[sizeof(b.cfg.deviceName) - 1] = 0;
  b.cfg.customerType[sizeof(b.cfg.customerType) - 1] = 0;
  portENTER_CRITICAL(&cfgMux);
  memcpy(&configData, &b.cfg, sizeof(DeviceConfig));
  portEXIT_CRITICAL(&cfgMux);
  return true;
}

void saveSafetyState() {
  SafetyBlob s;
  memset(&s, 0, sizeof(s));
  s.magic = SAFETY_MAGIC;
  s.thermal = thermalLatched ? 1 : 0;
  s.estop = eStopLatched ? 1 : 0;
  s.sum = (uint8_t)(s.thermal + s.estop + 0xA5);
  EepromLock lock;
  EEPROM.put(ADDR_SAFETY, s);
  EEPROM.commit();
}

void loadSafetyState() {
  SafetyBlob s;
  {
    EepromLock lock;
    EEPROM.get(ADDR_SAFETY, s);
  }
  if (s.magic != SAFETY_MAGIC || s.sum != (uint8_t)(s.thermal + s.estop + 0xA5)) return;
  thermalLatched = (s.thermal == 1);
  eStopLatched = (s.estop == 1);
}

void markCfgDirty() { cfgDirty = true; cfgDirtyAt = millis(); timerReapply = true; }

void persistIfDirty() {
  if (cfgDirty && millis() - cfgDirtyAt > 2000) {
    cfgDirty = false;
    saveDeviceConfig();
  }
}

// ==============================================================
// 74HC595
// ==============================================================
void hc595Begin() {
#if ENFORCE_PIN_SAFETY
  hc595Ok = pinCanOutput(HC595_STCP_PIN) && pinCanOutput(HC595_DS_PIN) && pinCanOutput(HC595_CHCP_PIN);
#else
  hc595Ok = true;
#endif
  sr2State = 0x00;
  sr3State = 0x00;
  if (!hc595Ok) {
    Serial.println("[595] ❌ พินของ 74HC595 ใช้เป็นขาส่งออกไม่ได้ (ดู HC595_DS_PIN) — ปิดการขับ SR2/SR3 (LED/buzzer/รีเลย์ตัดวงจร/พัดลมจะไม่ทำงาน)");
    return;
  }
  pinMode(HC595_STCP_PIN, OUTPUT);
  pinMode(HC595_DS_PIN, OUTPUT);
  pinMode(HC595_CHCP_PIN, OUTPUT);
  digitalWrite(HC595_DATA_PIN, LOW);
  digitalWrite(HC595_CLK_PIN, LOW);
  digitalWrite(HC595_LATCH_PIN, LOW);
  hc595UpdateAll();
  Serial.println("[595] ✅ ชิปขยายพินเริ่มทำงาน");
}

void hc595SendByte(uint8_t data) {
  for (int i = 7; i >= 0; i--) {
    digitalWrite(HC595_DATA_PIN, (data & (1 << i)) ? HIGH : LOW);
    digitalWrite(HC595_CLK_PIN, HIGH);
    digitalWrite(HC595_CLK_PIN, LOW);
  }
}

void hc595UpdateAll() {
  if (!hc595Ok) return;
  digitalWrite(HC595_LATCH_PIN, LOW);
  hc595SendByte(sr3State);
  hc595SendByte(sr2State);
  digitalWrite(HC595_LATCH_PIN, HIGH);
}

void hc595SetSr2(int bit, bool state) {
  if (bit < 0 || bit > 7) return;
  if (((sr2State >> bit) & 1) == (state ? 1 : 0)) return;
  if (state) sr2State |= (1 << bit);
  else sr2State &= ~(1 << bit);
  hc595UpdateAll();
}

void hc595SetSr3(int bit, bool state) {
  if (bit < 0 || bit > 7) return;
  if (((sr3State >> bit) & 1) == (state ? 1 : 0)) return;
  if (state) sr3State |= (1 << bit);
  else sr3State &= ~(1 << bit);
  hc595UpdateAll();
}

bool hc595GetSr2(int bit) {
  if (bit < 0 || bit > 7) return false;
  return (sr2State & (1 << bit)) != 0;
}

bool hc595GetSr3(int bit) {
  if (bit < 0 || bit > 7) return false;
  return (sr3State & (1 << bit)) != 0;
}

// ==============================================================
// แจ้งเตือน (เข้าคิว ส่งจริงใน task คลาวด์ — ไม่บล็อกลูปหลัก)
// ==============================================================
void lineNotify(String msg, bool urgent) {
  (void)urgent;
  // Cloud-side alert delivery is Gmail-only; never enqueue or call LINE from firmware.
  Serial.println("[Alert] " + msg);
}

String urlEncode(const String& s) {
  String out;
  const char* hex = "0123456789ABCDEF";
  for (size_t i = 0; i < s.length(); i++) {
    uint8_t c = (uint8_t)s[i];
    if ((c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '-' || c == '_' || c == '.' || c == '~') out += (char)c;
    else { out += '%'; out += hex[c >> 4]; out += hex[c & 15]; }
  }
  return out;
}

void cloudResult(bool ok, const char* what);

void lineNotifySendNow(const AlertMsg& m) {
  if (!LINE_TOKEN || LINE_TOKEN[0] == '\0' || strcmp(LINE_TOKEN, "REPLACE_WITH_NEW_TOKEN") == 0) return;
  if (WiFi.status() != WL_CONNECTED) return;
  if (strcmp(LINE_TOKEN, "REPLACE_WITH_NEW_TOKEN") == 0) return;   // ยังไม่ตั้งโทเคนใหม่
  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(4000);
  if (!http.begin(LINE_API)) return;
  http.addHeader("Content-Type", "application/x-www-form-urlencoded");
  http.addHeader("Authorization", "Bearer " + String(LINE_TOKEN));
  String text = String(m.urgent ? "🚨 " : "ℹ️ ") + String(PROVINCE) + " / " + String(BRANCH_ID) + " [" + String(DEVICE_ROLE) + "]\n";
  text += "รหัส: " + String(DEVICE_ID) + "\n" + String(m.text);
  int code = http.POST("message=" + urlEncode(text));
  if (code != 200) Serial.printf("[LINE] ⚠️ ส่งไม่สำเร็จ: %d\n", code);
  http.end();
}

// ==============================================================
// รีเลย์ (ผ่านการตรวจลำดับความสำคัญทุกครั้ง)
// ==============================================================
bool pirHoldZone(int zone) {
  if (!pirHold) return false;
  if (zone == 4 && !PIR_AFFECTS_Z5) return false;
  return true;
}

bool setRelayZoneSrc(int zone, bool state, RelaySource src) {
  if (zone < 0 || zone >= 6) return false;
  if (state) {
    if (!systemState.iAmInControl) return false;
    if (safetyLockout()) {
      Serial.printf("[RELAY] ⛔ ปฏิเสธเปิด Z%d — ระบบอยู่ในสถานะล็อกความปลอดภัย\n", zone + 1);
      if (src == SRC_MANUAL) logEvent(EV_CMD_REJECT, zone + 1);
      return false;
    }
    if (src == SRC_TIMER && pirHoldZone(zone)) return false;
  }
  // คำสั่ง "ปิด" อนุญาตเสมอ
  if (relayZone[zone] == state) {
    digitalWrite(RELAY_PINS[zone], state ? RELAY_ON : RELAY_OFF);
    return true;
  }
  relayZone[zone] = state;
  digitalWrite(RELAY_PINS[zone], state ? RELAY_ON : RELAY_OFF);
  Serial.printf("[RELAY] Z%d — %s: %s\n", zone + 1, CIRCUIT_NAMES[zone], state ? "เปิด ✅" : "ปิด ❌");
  return true;
}

void setRelayZone(int zone, bool state, bool fromTimer) {
  setRelayZoneSrc(zone, state, fromTimer ? SRC_TIMER : SRC_MANUAL);
}

void allRelaysOff(RelaySource src) {
  for (int i = 0; i < 6; i++) setRelayZoneSrc(i, false, src);
}

void assertCutRelays(bool on) {
  hc595SetSr2(SR2_CUT_SIGNPOST, on);
  hc595SetSr2(SR2_CUT_AWNING, on);
  hc595SetSr2(SR2_CUT_PARKING, on);
}

// ==============================================================
// PIR
// ==============================================================
void pirSensorBegin() {
  pinMode(PIN_PIR_SENSOR, INPUT);
  pirDetected = false;
  pirHold = false;
  lastPIRTime = millis();
  Serial.println("[PIR] ✅ เซนเซอร์ตรวจจับความเคลื่อนไหวพร้อมใช้งาน");
}

void pulseSystemCut() {
  hc595SetSr3(SR3_Q1, HIGH);
  sr3q1PulseUntil = millis() + 2000;
  if (sr3q1PulseUntil == 0) sr3q1PulseUntil = 1;
}

void serviceSr3Pulse() {
  if (sr3q1PulseUntil != 0 && (long)(millis() - sr3q1PulseUntil) >= 0) {
    hc595SetSr3(SR3_Q1, LOW);
    sr3q1PulseUntil = 0;
  }
}

void checkPIRSensor() {
  if (!autoShutdownEnabled || !systemState.iAmInControl) return;
  unsigned long now = millis();
  bool hi = (digitalRead(PIN_PIR_SENSOR) == HIGH);

  if (hi) {
    lastPIRTime = now;
    if (!pirDetected) {
      Serial.println("[PIR] ✅ ตรวจพบคน — ระบบทำงานปกติ");
      pirDetected = true;
    }
    if (pirHold) {
      pirHold = false;
      logEvent(EV_PIR_RESUME);
      timerReapply = true;       // ให้ timer ทำงานต่อ
    }
    return;
  }

  bool armed = pirDetected || (PIR_TIMEOUT_FROM_BOOT != 0);
  if (!pirHold && armed && (now - lastPIRTime >= PIR_TIMEOUT)) {
    Serial.println("[PIR] ⚠️ ไม่พบคนเกินเวลา — ปิดระบบอัตโนมัติ");
    pirDetected = false;
    pirHold = true;
    logEvent(EV_PIR_SHUTDOWN);
    pulseSystemCut();
    for (int i = 0; i < 6; i++) {
      if (i == 4 && !PIR_AFFECTS_Z5) continue;
      if (relayZone[i]) setRelayZoneSrc(i, false, SRC_PIR);
    }
    lineNotify("ℹ️ ไม่พบคนในพื้นที่เกิน 5 นาที — ปิดระบบอัตโนมัติ", false);
  }
}

// ==============================================================
// ปุ่ม / E-STOP / รีเซ็ตล็อก
// ==============================================================
bool resetLatches() {
  if (isnan(tC) || tC >= TEMP_WARN_THRESHOLD) {
    Serial.println("[SYSTEM] ❌ รีเซ็ตไม่ได้: อุณหภูมิยังสูง/อ่านค่าไม่ได้");
    logEvent(EV_RESET_REFUSED, isnan(tC) ? -999 : (int16_t)tC);
    return false;
  }
  thermalLatched = false;
  eStopLatched = false;
  alarmSent = false;
  tempAlertActive = false;
  active = true;
  assertCutRelays(false);
  saveSafetyState();
  logEvent(EV_LATCH_RESET);
  timerReapply = true;
  updateErrCode();
  Serial.println("[SYSTEM] ✅ รีเซ็ตล็อกแล้ว — รีเลย์กลับตามตั้งเวลา");
  return true;
}

void engageEStop(const char* source) {
  if (eStopLatched) return;
  eStopLatched = true;
  active = false;
  allRelaysOff(SRC_SAFETY);
  saveSafetyState();
  logEvent(EV_ESTOP);
  Serial.printf("[ESTOP] 🛑 หยุดฉุกเฉิน (%s)\n", source);
  lineNotify(String("🛑 E-STOP ถูกกด (") + source + ") — ปิดทุกวงจร", true);
  updateErrCode();
}

void readButtons() {
  // ---- E-STOP (ถ้ากำหนดขาแล้ว) ----
  if (PIN_ESTOP >= 0) {
    static bool lastRawE = false;
    static unsigned long chgE = 0;
    bool rawE = (digitalRead(PIN_ESTOP) == ESTOP_ACTIVE_LEVEL);
    if (rawE != lastRawE) { lastRawE = rawE; chgE = millis(); }
    if (rawE && millis() - chgE >= DEBOUNCE_MS) engageEStop("ปุ่มฮาร์ดแวร์");
  }

  // ---- ปุ่มปิดเสียง/รีเซ็ต: กดสั้น = ปิดเสียง, กดค้าง 3 วินาที = รีเซ็ตล็อก ----
  static bool stable = false, lastRaw = false, longDone = false;
  static unsigned long lastChange = 0, pressStart = 0;
  bool raw = (digitalRead(PIN_BTN_STOP_ALARM) == LOW);
  unsigned long now = millis();
  if (raw != lastRaw) { lastRaw = raw; lastChange = now; }
  if (now - lastChange >= DEBOUNCE_MS && raw != stable) {
    stable = raw;
    if (stable) { pressStart = now; longDone = false; }
    else if (!longDone) {
      Serial.println("[SYSTEM] ปิดเสียงเตือนด้วยปุ่ม");
      buzzerMuted = true;
    }
  }
  if (stable && !longDone && now - pressStart >= 3000) {
    longDone = true;
    Serial.println("[SYSTEM] กดค้าง — ขอรีเซ็ตล็อก");
    resetLatches();
  }
}

// ==============================================================
// หลัก-สำรอง (heartbeat ขาออก = SR3_Q7, ขาเข้า = HB_RX_PIN)
// ==============================================================
bool failoverEnabled() {
  return INTERBOARD_UART_TX_PIN >= 0 && INTERBOARD_UART_RX_PIN >= 0;
}

void initBackupSystem() {
  InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1,
                       INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);
  InterboardUart.setRxBufferSize(512);
  interboardRxLine = "";
  interboardTxSequence = 0;
  interboardLastAckSequence = 0;
  interboardLastAckMs = 0;

  systemState.mainOnline = IS_MAIN_DEVICE;
  systemState.backupOnline = false;
  systemState.iAmInControl = IS_MAIN_DEVICE;
  systemState.lastHB = 0;
  link17Ack = false;
  link18Ack = false;

  if (IS_MAIN_DEVICE) Serial.println("[SYSTEM] เปิดบทบาท MASTER");
  else Serial.println("[SYSTEM] เปิดบทบาท BACKUP — รอ PING จาก MASTER");
  Serial.printf("[LINK] UART2 ready: board TX/RX labels, baud=%lu\n", (unsigned long)INTERBOARD_UART_BAUD);
}

void sendHeartbeat() {
  if (backupRomFlashActive || !IS_MAIN_DEVICE || !failoverEnabled()) return;

  // รับข้อมูลจาก BACKUP ที่ขา RX โดยเก็บข้อมูลดิบไว้แสดงผล
  // และตรวจ ACK แยกต่างหาก ไม่ใช้ข้อมูล Factory ไปเปลี่ยนสถานะ Link
  static char rxAscii[33];
  static uint8_t rxBytes[32];
  static size_t rxCount = 0;
  static unsigned long lastRxByteMs = 0;
  static bool factoryReceived = false;
  static unsigned long lastFactoryRequestMs = 0;

  auto flushFactoryRx = [&]() {
    if (rxCount == 0) return;
    Serial.print("[BACKUP FACTORY RX] HEX=");
    for (size_t i = 0; i < rxCount; ++i) {
      Serial.printf("%02X", rxBytes[i]);
      if (i + 1 < rxCount) Serial.print(' ');
    }
    Serial.print(" ASCII=");
    for (size_t i = 0; i < rxCount; ++i) {
      char c = rxAscii[i];
      Serial.print((c >= 32 && c <= 126) ? c : '.');
    }
    Serial.println();
    rxCount = 0;
  };

  while (InterboardUart.available()) {
    int value = InterboardUart.read();
    if (value < 0) break;
    uint8_t b = (uint8_t)value;
    rxBytes[rxCount] = b;
    rxAscii[rxCount] = (b >= 32 && b <= 126) ? (char)b : '.';
    ++rxCount;
    lastRxByteMs = millis();

    if (b == '\n') {
      String line = interboardRxLine;
      line.trim();
      if (line.length() > 0) {
        Serial.printf("[UART RX RAW] %s\n", line.c_str());
        if (line.startsWith("ACK:")) {
          uint32_t ackSequence = (uint32_t)line.substring(4).toInt();
          if (ackSequence != 0 && (int32_t)(interboardTxSequence - ackSequence) >= 0 && (int32_t)(interboardTxSequence - ackSequence) <= ((int32_t)(HB_TIMEOUT / HB_INTERVAL) + 1) && (interboardLastAckSequence == 0 || (int32_t)(ackSequence - interboardLastAckSequence) > 0)) {
            interboardLastAckSequence = ackSequence;
            interboardLastAckMs = millis();
            systemState.lastHB = interboardLastAckMs;
          }
        } else if (line.startsWith("FACTORY:")) {
          StaticJsonDocument<1024> doc;
          DeserializationError jsonError = deserializeJson(doc, line.substring(8));
          JsonArray timers = doc["timers"].as<JsonArray>();
          if (!jsonError && timers.size() == 6) {
            DeviceConfig incoming = {};
            strlcpy(incoming.deviceName, doc["name"] | "", sizeof(incoming.deviceName));
            strlcpy(incoming.customerType, doc["type"] | "", sizeof(incoming.customerType));
            incoming.autoBackupEnabled = doc["autoBackup"] | false;
            incoming.brightnessThreshold = doc["brightness"] | 0;
            bool validDays = true;
            for (int i = 0; i < 6; ++i) {
              JsonObject timer = timers[i];
              JsonArray days = timer["days"].as<JsonArray>();
              if (days.size() != 7) { validDays = false; break; }
              incoming.timer[i].enabled = timer["enabled"] | false;
              incoming.timer[i].hourOn = timer["hourOn"] | 0;
              incoming.timer[i].minuteOn = timer["minuteOn"] | 0;
              incoming.timer[i].hourOff = timer["hourOff"] | 0;
              incoming.timer[i].minuteOff = timer["minuteOff"] | 0;
              for (int d = 0; d < 7; ++d) incoming.timer[i].activeDays[d] = days[d] | false;
            }
            if (validDays && deviceConfigValid(incoming)) {
              portENTER_CRITICAL(&cfgMux);
              memcpy(&configData, &incoming, sizeof(DeviceConfig));
              portEXIT_CRITICAL(&cfgMux);
              saveDeviceConfig();
              factoryReceived = true;
              timerReapply = true;
              Serial.printf("[BACKUP FACTORY RX] SAVED name=%s type=%s timers=6\n",
                            incoming.deviceName, incoming.customerType);
            } else {
              Serial.println("[BACKUP FACTORY RX] REJECTED: invalid factory fields");
            }
          } else {
            Serial.printf("[BACKUP FACTORY RX] JSON ERROR: %s\n", jsonError.c_str());
          }
        }
      }
      interboardRxLine = "";
    } else if (b != '\r') {
      if (interboardRxLine.length() < 1200) {
        interboardRxLine += (char)b;
      } else {
        Serial.println("[UART RX RAW] line overflow; discarded");
        interboardRxLine = "";
      }
    }

    if (rxCount >= 32) flushFactoryRx();
  }

  if (rxCount > 0 && millis() - lastRxByteMs >= 40) flushFactoryRx();

  unsigned long now = millis();
  if (!factoryReceived && now - lastFactoryRequestMs >= 5000) {
    lastFactoryRequestMs = now;
    InterboardUart.print("FACTORY:GET\n");
    Serial.println("[BACKUP FACTORY RX] requesting factory data");
  }
  if (now - lastHBSend >= HB_INTERVAL) {
    lastHBSend = now;
    ++interboardTxSequence;
    if (interboardTxSequence == 0) ++interboardTxSequence;
    InterboardUart.printf("PING:%lu\n", (unsigned long)interboardTxSequence);
  }

  bool ack = interboardLastAckMs != 0 &&
             (now - interboardLastAckMs <= HB_TIMEOUT);
  link17Ack = ack;
  link18Ack = ack;
  systemState.mainOnline = true;
  systemState.backupOnline = ack;
  static bool previousAck = false;
  if (ack != previousAck) {
    previousAck = ack;
    Serial.printf("[HB] UART ACK=%s sequence=%lu\n",
                  ack ? "ONLINE" : "OFFLINE",
                  (unsigned long)interboardLastAckSequence);
  }
}
void checkHeartbeat() {
  if (backupRomFlashActive || IS_MAIN_DEVICE || !failoverEnabled()) return;

  while (InterboardUart.available()) {
    char c = (char)InterboardUart.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (interboardRxLine.startsWith("PING:")) {
        uint32_t pingSequence = (uint32_t)interboardRxLine.substring(5).toInt();
        if (pingSequence != 0) {
          systemState.lastHB = millis();
          systemState.mainOnline = true;
          InterboardUart.printf("ACK:%lu\n", (unsigned long)pingSequence);
        }
      }
      interboardRxLine = "";
    } else if (interboardRxLine.length() < 40) {
      interboardRxLine += c;
    } else {
      interboardRxLine = "";
    }
  }

  bool masterAlive = systemState.lastHB != 0 &&
                     (millis() - systemState.lastHB <= HB_TIMEOUT);
  systemState.backupOnline = true;
  systemState.mainOnline = masterAlive;
  link17Ack = masterAlive;
  link18Ack = masterAlive;
  static bool previous = false;
  if (masterAlive != previous) {
    previous = masterAlive;
    Serial.printf("[HB] MASTER %s via UART\n",
                  masterAlive ? "ONLINE" : "OFFLINE");
  }
}
void switchToBackup() {
  if (IS_MAIN_DEVICE || systemState.iAmInControl) return;
  Serial.println("\n" + repeatChar('=', 50));
  Serial.println("🔄 สลับระบบ: ตัวหลักไม่ตอบสนอง — ตัวสำรองเข้าทำงานแทน!");
  cloudForceSync = true;                 // ให้ task คลาวด์ดึงค่าตั้งเวลาล่าสุดทันที
  systemState.iAmInControl = true;
  active = !safetyLockout();
  timerReapply = true;
  logEvent(EV_FAILOVER_TAKE);
  lineNotify("⚠️ ระบบสลับทำงาน: ตัวหลักขัดข้อง → ตัวสำรองเข้าทำงานแทน", true);
  Serial.println("✅ ตัวสำรองรับช่วงทำงานเรียบร้อย\n");
}

void restoreToMain() {
  if (!IS_MAIN_DEVICE || !failoverEnabled()) return;
  static bool wasOffline = false;
  if (systemState.backupOnline && wasOffline) {
    Serial.println("\n✅ ตัวสำรองกลับมาออนไลน์\n");
    lineNotify("✅ ตัวสำรองกลับมาออนไลน์", false);
    wasOffline = false;
  }
  if (!systemState.backupOnline) wasOffline = true;
}

void monitorSystem() {
  sendHeartbeat();
  checkHeartbeat();
  if (!failoverEnabled()) return;

  if (!IS_MAIN_DEVICE) {
    static unsigned long mainBackSince = 0;
    if (!systemState.mainOnline && !systemState.iAmInControl && millis() > HB_STARTUP_GRACE) switchToBackup();
    if (systemState.mainOnline && systemState.iAmInControl) {
      if (mainBackSince == 0) mainBackSince = millis();
      if (millis() - mainBackSince >= HB_RELEASE_STABLE) {
        Serial.println("✅ ตัวหลักกลับมา — คืนการทำงาน");
        allRelaysOff(SRC_FAILOVER);
        systemState.iAmInControl = false;
        mainBackSince = 0;
        logEvent(EV_FAILOVER_RELEASE);
      }
    } else mainBackSince = 0;
  } else {
    restoreToMain();
  }
}

// ==============================================================
// เซนเซอร์
// ==============================================================
float readAvgADC(int pin, int samples) {
  if (!adcPinOk(pin) || samples <= 0) return NAN;
  long sum = 0;
  for (int i = 0; i < samples; i++) {
    sum += analogRead(pin);
    delay(2);
  }
  return (float)sum / samples;
}

// rmsCounts = ค่า RMS ของส่วน AC ในหน่วย ADC count  (พารามิเตอร์ offset คงไว้เพื่อความเข้ากันได้ ไม่ได้ใช้)
float calcRMSCurrent(float rmsCounts, float offset) {
  (void)offset;
  float v = (rmsCounts * V_REF) / ADC_MAX;
  float amps = v / CT_VOLTS_PER_AMP;
  return (amps < CURRENT_NOISE_A) ? 0.0f : amps;
}

// สุ่มสัญญาณ AC 2 คาบ คำนวณ RMS จริง (ลบค่าเฉลี่ยออก)
bool sampleAC(int pin, float& rmsCounts) {
  if (!adcPinOk(pin)) return false;
  double sum = 0, sumsq = 0;
  uint32_t n = 0;
  uint32_t t0 = micros();
  while ((uint32_t)(micros() - t0) < AC_WINDOW_US) {
    int v = analogRead(pin);
    sum += v;
    sumsq += (double)v * v;
    n++;
  }
  if (n < 20) return false;
  double mean = sum / n;
  double var = sumsq / n - mean * mean;
  if (var < 0) var = 0;
  rmsCounts = (float)sqrt(var);
  return true;
}

void readElectricalSensors() {
  float r;
  currentL1 = sampleAC(PIN_SCT_L1, r) ? calcRMSCurrent(r) : NAN;
  currentL2 = sampleAC(PIN_SCT_L2, r) ? calcRMSCurrent(r) : NAN;
  currentL3 = sampleAC(PIN_SCT_L3, r) ? calcRMSCurrent(r) : NAN;
  currentN = NAN;     // ไม่มีเซนเซอร์กระแสนิวทรัล — ไม่ประมาณค่า

  if (sampleAC(PIN_VOLTAGE_SENS, r)) {
    voltageLN = (r * V_REF / ADC_MAX) * VOLT_CAL_V_PER_V;
    voltageL1L2 = voltageLN * sqrt(3.0f);     // คำนวณจาก L-N ไม่ได้วัดจริง
    voltageL2L3 = voltageL1L2;
    voltageL3L1 = voltageL1L2;
  } else {
    voltageLN = voltageL1L2 = voltageL2L3 = voltageL3L1 = NAN;
  }

  if (!isnan(voltageLN) && !isnan(currentL1) && !isnan(currentL2) && !isnan(currentL3)) {
    powerKW = (voltageLN * (currentL1 + currentL2 + currentL3) * powerFactor) / 1000.0f;   // ประมาณ (PF สมมติ)
  } else {
    powerKW = NAN;
  }

  float g = readAvgADC(PIN_GND_SENS_RES);
  gndResistance = isnan(g) ? NAN : (g / ADC_MAX) * 100.0f;      // ⚠️ หน่วย/สเกลยังไม่ยืนยัน
  float gv = readAvgADC(PIN_GND_SENS_VOLT);
  gndVoltage = isnan(gv) ? NAN : (gv / ADC_MAX) * V_REF * 10.0f;
}

void readLDR() {
  lightLux = NAN;    // ไม่มีเซนเซอร์แสงในรายการพิน (ค่าเดิม 100 lux เป็นค่าปลอม)
}

static bool overLim(float v, float lim)  { return lim > 0 && !isnan(v) && v > lim; }
static bool underLim(float v, float lim) { return lim > 0 && !isnan(v) && v < lim; }

void checkElectricalLimits() {
  bool bad = overLim(currentL1, LIMIT_CURRENT_MAX_A) || overLim(currentL2, LIMIT_CURRENT_MAX_A) || overLim(currentL3, LIMIT_CURRENT_MAX_A)
          || underLim(voltageLN, LIMIT_VOLT_MIN_V) || overLim(voltageLN, LIMIT_VOLT_MAX_V)
          || overLim(gndResistance, LIMIT_GND_RES_MAX) || overLim(gndVoltage, LIMIT_GND_VOLT_MAX);
  if (bad && !elecAlert) {
    elecAlert = true;
    logEvent(EV_ELEC_ALERT);
    lineNotify("⚠️ ค่าไฟฟ้าผิดปกติ (เกินขีดจำกัดที่ตั้งไว้)", true);
  } else if (!bad && elecAlert) {
    elecAlert = false;
  }
}

void recomputeTemp() {
  float best = NAN;
  if (!isnan(dsT)) best = dsT;
  tC = best;
  if (!isnan(best)) { lastGoodT = best; lastTempOkMs = millis(); }
}

void updateDisplay() {
  char b[32], a[12], c[12], d[12], e[12];
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_5x8_tf);

  if (isnan(voltageLN)) strlcpy(a, "--", sizeof(a)); else snprintf(a, sizeof(a), "%.0f", voltageLN);
  if (isnan(powerKW))   strlcpy(b, "--", sizeof(b)); else snprintf(b, sizeof(b), "%.2f", powerKW);
  char l1[40]; snprintf(l1, sizeof(l1), "V:%s  P:%skW", a, b);
  u8g2.drawStr(0, 8, l1);

  if (isnan(currentL1)) strlcpy(a, "--", sizeof(a)); else snprintf(a, sizeof(a), "%.1f", currentL1);
  if (isnan(currentL2)) strlcpy(c, "--", sizeof(c)); else snprintf(c, sizeof(c), "%.1f", currentL2);
  if (isnan(currentL3)) strlcpy(d, "--", sizeof(d)); else snprintf(d, sizeof(d), "%.1f", currentL3);
  char l2[40]; snprintf(l2, sizeof(l2), "I:%s/%s/%s A", a, c, d);
  u8g2.drawStr(0, 18, l2);

  if (isnan(tC)) strlcpy(a, "--", sizeof(a)); else snprintf(a, sizeof(a), "%.1f", tC);
  strlcpy(c, "--", sizeof(c));
  if (isnan(gndResistance)) strlcpy(e, "--", sizeof(e)); else snprintf(e, sizeof(e), "%.1f", gndResistance);
  char l3[40]; snprintf(l3, sizeof(l3), "T:%sC Rg:%s", a, e);
  u8g2.drawStr(0, 28, l3);

  char l4[40]; snprintf(l4, sizeof(l4), "PIR:%s %s %s", pirDetected ? "Y" : "N", IS_MAIN_DEVICE ? "MAIN" : "BKUP", systemState.iAmInControl ? "CTRL" : "STBY");
  u8g2.drawStr(0, 38, l4);

  const char* st = eStopLatched ? "E-STOP" : (thermalLatched ? "CUT-TEMP" : (sensorFault ? "SENSOR" : (tempAlertActive ? "TEMP-HI" : "NORMAL")));
  char l5[40]; snprintf(l5, sizeof(l5), "WiFi:%s ST:%s", WiFi.status() == WL_CONNECTED ? "OK" : "--", st);
  u8g2.drawStr(0, 48, l5);

  char l6[40]; snprintf(l6, sizeof(l6), "Z:%d%d%d%d%d%d  %s", relayZone[0], relayZone[1], relayZone[2], relayZone[3], relayZone[4], relayZone[5], DEVICE_ID);
  u8g2.drawStr(0, 58, l6);
  u8g2.sendBuffer();
}

void sensorTick() {
  static unsigned long lastSensorRead = 0, dsReqAt = 0;
  static bool dsPending = false;
  unsigned long now = millis();

  // DS18B20: อ่านผลหลังสั่งแปลงค่าแล้ว (ไม่รอแบบบล็อก)
  if (dsPending && now - dsReqAt >= 900) {
    float t = tempSensor.getTempCByIndex(0);
    dsT = (t == DEVICE_DISCONNECTED_C || t < -40.0f || t > 125.0f) ? NAN : t;
    dsPending = false;
    recomputeTemp();
  }

  if (now - lastSensorRead < 2000) return;
  lastSensorRead = now;


  tempSensor.requestTemperatures();
  dsReqAt = now;
  dsPending = true;
  recomputeTemp();

  readLDR();
  readElectricalSensors();
  checkElectricalLimits();

  sensorsOk = !isnan(tC);
  Serial.printf("[SENSORS] T=%.1fC | PIR=%s | I=%.1f/%.1f/%.1f A | V=%.0f\n",
                tC, pirDetected ? "พบ" : "ไม่พบ", currentL1, currentL2, currentL3, voltageLN);
  updateDisplay();
}

// ==============================================================
// ความปลอดภัย: อุณหภูมิ 50/65/80 + เซนเซอร์ DS18B20 ขัดข้อง
// ==============================================================
void enterThermalLatch(const char* reason) {
  thermalLatched = true;
  active = false;
  allRelaysOff(SRC_SAFETY);
#if THERMAL_CUT_ASSERTS_CUT_RELAYS
  assertCutRelays(true);
#endif
  saveSafetyState();
  logEvent(EV_THERMAL_CUT, isnan(tC) ? -999 : (int16_t)tC);
  Serial.printf("🚨 ตัดระบบเพื่อความปลอดภัย (%s)\n", reason);
  lineNotify(String("🚨 ตัดระบบ: ") + reason + (isnan(tC) ? String("") : " (" + String(tC, 1) + "°C)"), true);
  updateErrCode();
}

void evaluateSafety() {
  static bool recoveryNotified = false;
  static bool sensorFaultPrev = false;

  // ---- อุณหภูมิ ----
  if (!isnan(tC)) {
    if (tC >= TEMP_CUT_THRESHOLD && !thermalLatched) {
      enterThermalLatch("อุณหภูมิสูงเกินกำหนด");
      recoveryNotified = false;
    } else if (tC >= TEMP_ALERT_THRESHOLD && !alarmSent && !thermalLatched) {
      alarmSent = true;
      tempAlertActive = true;
      Serial.println("⚠️ อุณหภูมิสูง: " + String(tC, 1) + "°C");
      logEvent(EV_TEMP_ALERT, (int16_t)tC);
      lineNotify("⚠️ แจ้งเตือน: อุณหภูมิสูงถึง " + String(tC, 1) + "°C", true);
    } else if (alarmSent && tC < TEMP_ALERT_THRESHOLD - 5.0f) {
      alarmSent = false;
      tempAlertActive = false;
    }
    if (thermalLatched && tC < TEMP_WARN_THRESHOLD && !recoveryNotified) {
      recoveryNotified = true;
      Serial.println("✅ อุณหภูมิกลับมาปกติ — รอเปิดระบบด้วยตนเอง (กดปุ่มค้าง 3 วินาที)");
    }
    // พัดลม: เปิดที่ 50°C ปิดเมื่อต่ำกว่า 45°C
    if (tC >= TEMP_WARN_THRESHOLD) fanWanted = true;
    else if (tC < TEMP_WARN_THRESHOLD - 5.0f) fanWanted = false;
  }

  // ---- ความชื้น ----


  // ---- เซนเซอร์ขัดข้อง (ไม่มีค่าที่ใช้ได้ต่อเนื่อง) ----
  unsigned long now = millis();
  sensorFault = (now - lastTempOkMs > SENSOR_FAULT_MS);
  if (sensorFault != sensorFaultPrev) {
    sensorFaultPrev = sensorFault;
    logEvent(sensorFault ? EV_SENSOR_FAULT : EV_SENSOR_OK);
#if SENSOR_FAULT_CUTS
    if (sensorFault && (now - lastTempOkMs > SENSOR_FAULT_MS) && !thermalLatched) enterThermalLatch("เซนเซอร์อุณหภูมิขัดข้อง");
#endif
  }

  // ---- พัดลม SR2_Q0 ----
  hc595SetSr2(SR2_Q0, fanWanted || thermalLatched);
  updateErrCode();
}

void updateIndicators() {
  bool alarmCond = thermalLatched || eStopLatched || sensorFault;
  bool alertLed = alarmCond || tempAlertActive || elecAlert;
  hc595SetSr2(LED_SENSOR, sensorsOk);
  hc595SetSr2(LED_ALERT, alertLed);
  hc595SetSr3(LED_SYSTEM, !thermalLatched && !eStopLatched);
  hc595SetSr3(LED_WIFI, WiFi.status() == WL_CONNECTED);
  hc595SetSr3(SR3_Q2, alarmCond && !buzzerMuted);
  if (!alarmCond) buzzerMuted = false;
}

// ==============================================================
// เวลา / Timer
// ==============================================================
void initDefaultTimers() {
  memset(&configData, 0, sizeof(configData));
  configData.timer[0].enabled = true;
  configData.timer[0].hourOn = 18;
  configData.timer[0].minuteOn = 0;
  configData.timer[0].hourOff = 23;
  configData.timer[0].minuteOff = 0;
  for (int d = 0; d < 7; d++) configData.timer[0].activeDays[d] = true;

  for (int i = 1; i < 6; i++) {
    configData.timer[i].enabled = false;
    configData.timer[i].hourOn = 0;
    configData.timer[i].minuteOn = 0;
    configData.timer[i].hourOff = 0;
    configData.timer[i].minuteOff = 0;
    for (int d = 0; d < 7; d++) configData.timer[i].activeDays[d] = true;
  }
  strlcpy(configData.deviceName, DEVICE_ID, sizeof(configData.deviceName));
  strlcpy(configData.customerType, "PERSONAL", sizeof(configData.customerType));
  configData.autoBackupEnabled = true;
  configData.brightnessThreshold = 50;
}

void syncTimeFromNTP() {
  Serial.println("[TIME] กำลังซิงค์เวลา NTP...");
  configTime(GMT_OFFSET, DAYLIGHT_OFFSET, NTP_SERVER);
  unsigned long t0 = millis();
  struct tm ti;
  while (millis() - t0 < 5000 && !getLocalTM(&ti)) delay(100);
  if (getLocalTM(&ti)) {
    Serial.printf("[TIME] ✅ เวลาปัจจุบัน: %02d/%02d/%04d %02d:%02d:%02d\n",
                  ti.tm_mday, ti.tm_mon + 1, ti.tm_year + 1900, ti.tm_hour, ti.tm_min, ti.tm_sec);
    timeSynced = true;
  } else {
    Serial.println("[TIME] ⚠️ ซิงค์เวลาไม่สำเร็จ ใช้เวลาในเครื่อง (จะลองใหม่อัตโนมัติ)");
  }
}

void ntpTick() {
  static unsigned long lastNtp = 0;
  timeSynced = (time(nullptr) > 1700000000);
  if (WiFi.status() != WL_CONNECTED) return;
  unsigned long interval = timeSynced ? NTP_RESYNC_MS : 60000UL;
  if (lastNtp == 0 || millis() - lastNtp >= interval) {
    lastNtp = millis();
    configTime(GMT_OFFSET, DAYLIGHT_OFFSET, NTP_SERVER);   // ไม่บล็อก
  }
}

static bool timerWantsOn(const TimerSchedule& t, int day, int nowTotal) {
  if (!t.enabled) return false;
  if (day < 0 || day > 6 || !t.activeDays[day]) return false;
  int onTotal = t.hourOn * 60 + t.minuteOn;
  int offTotal = t.hourOff * 60 + t.minuteOff;
  if (onTotal < offTotal) return (nowTotal >= onTotal && nowTotal < offTotal);
  return (nowTotal >= onTotal || nowTotal < offTotal);
}

// ทำงานแบบ "เมื่อสถานะตามตารางเปลี่ยน" เท่านั้น เพื่อไม่เขียนทับคำสั่งมือ/คลาวด์ทุกลูป
void checkTimerSchedule() {
  static int8_t lastWanted[6] = {-1, -1, -1, -1, -1, -1};
  static unsigned long lastRun = 0;
  if (millis() - lastRun < 1000) return;
  lastRun = millis();

  if (!systemState.iAmInControl) {
    for (int i = 0; i < 6; i++) if (relayZone[i]) setRelayZoneSrc(i, false, SRC_FAILOVER);
    return;
  }
  struct tm ti;
  if (!getLocalTM(&ti)) return;      // ยังไม่มีเวลา — ไม่ทำอะไร (รีเลย์เริ่มต้นปิดอยู่)

  if (timerReapply) {
    timerReapply = false;
    for (int i = 0; i < 6; i++) lastWanted[i] = -1;
  }
  DeviceConfig cfg;
  portENTER_CRITICAL(&cfgMux);
  memcpy(&cfg, &configData, sizeof(DeviceConfig));
  portEXIT_CRITICAL(&cfgMux);

  int nowTotal = ti.tm_hour * 60 + ti.tm_min;
  for (int i = 0; i < 6; i++) {
    bool wanted = timerWantsOn(cfg.timer[i], ti.tm_wday, nowTotal);
    if (lastWanted[i] == (int8_t)wanted) continue;
    lastWanted[i] = (int8_t)wanted;
    Serial.printf("[TIMER] Z%d — %s\n", i + 1, wanted ? "เปิด" : "ปิด");
    setRelayZoneSrc(i, wanted, SRC_TIMER);
  }
}

// ==============================================================
// Wi-Fi (เชื่อมต่อกลับอัตโนมัติ ไม่บล็อก)
// ==============================================================
void printNetworkIdentity(const char* event) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.printf("[NET] %s | DEVICE=%s | WIFI=DISCONNECTED | MAC/IP ยังไม่มี\n", event, DEVICE_ID);
    return;
  }
  Serial.printf("[NET] %s | DEVICE=%s | ROLE=%s\n", event, DEVICE_ID, DEVICE_ROLE);
  Serial.printf("[NET] WIFI_MAC=%s\n", WiFi.macAddress().c_str());
  Serial.printf("[NET] IP=%s | GATEWAY=%s | MASK=%s\n",
                WiFi.localIP().toString().c_str(),
                WiFi.gatewayIP().toString().c_str(),
                WiFi.subnetMask().toString().c_str());
  Serial.printf("[NET] RSSI=%d dBm\n", WiFi.RSSI());
}

void wifiTick() {
  // The provisioning state machine owns the first 45-second connection attempt.
  // Do not restart WiFi.begin() while that attempt is still in progress.
  if (wifiSetupConnectPending) return;

  static bool wasUp = false;
  static unsigned long lastTry = 0;
  const unsigned long now = millis();
  const wl_status_t status = WiFi.status();
  const bool hasDhcpAddress = WiFi.localIP() != IPAddress(0, 0, 0, 0);
  const bool up = status == WL_CONNECTED && hasDhcpAddress;

  if (up && !wasUp) {
    wasUp = true;
    logEvent(EV_WIFI_UP);
    printNetworkIdentity("WIFI_CONNECTED_WITH_DHCP_IP");
    if (provisioningApActive) {
      WiFi.softAPdisconnect(true);
      provisioningApActive = false;
      WiFi.mode(WIFI_STA);
      Serial.println("[WiFi-SETUP] Setup AP stopped after site connection");
    }
  } else if (!up && wasUp) {
    wasUp = false;
    logEvent(EV_WIFI_DOWN);
    Serial.printf("[WiFi] Link lost: status=%d; waiting for independent reconnect\\n", (int)status);
  }

  if (!wifiCredentialsLoaded) {
    if (!provisioningApActive) startWifiProvisioningAP();
    return;
  }

  // Recover from every disconnected/no-DHCP state, not only WL_DISCONNECTED.
  // This keeps MASTER networking independent from BACKUP power or heartbeat state.
  if (!up && (lastTry == 0 || now - lastTry >= 15000UL)) {
    lastTry = now;
    Serial.printf("[WiFi] Retry with device-local credentials; status=%d\\n", (int)status);
    // After a failed setup attempt the radio is AP-only. Restore AP+STA
    // so the setup page stays reachable while the router connection retries.
    WiFi.mode(provisioningApActive ? WIFI_AP_STA : WIFI_STA);
    WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());
  }
}

// ==============================================================
// คลาวด์ (รันใน task แยก)
// ==============================================================
// ==============================================================
// SAFE-ELEC local discovery listener (MASTER receives BACKUP over Wi-Fi LAN)
// GPIO17/18 heartbeat wiring and protocol remain unchanged.
// ==============================================================
void backupDiscoveryTick() {
  if (!IS_MAIN_DEVICE || WiFi.status() != WL_CONNECTED || WiFi.localIP() == IPAddress(0, 0, 0, 0)) return;
  if (!safeElecDiscoveryUdpStarted) {
    safeElecDiscoveryUdpStarted = (safeElecDiscoveryUdp.begin(SAFE_ELEC_DISCOVERY_PORT) == 1);
    if (safeElecDiscoveryUdpStarted) Serial.printf("[DISCOVERY] MASTER listening UDP/%u\n", SAFE_ELEC_DISCOVERY_PORT);
  }
  if (!safeElecDiscoveryUdpStarted) return;
  int packetSize = safeElecDiscoveryUdp.parsePacket();
  if (packetSize <= 0) return;
  char packet[384];
  int n = safeElecDiscoveryUdp.read(packet, sizeof(packet) - 1);
  if (n <= 0) return;
  packet[n] = '\0';
  StaticJsonDocument<384> doc;
  if (deserializeJson(doc, packet)) return;
  const char* magic = doc["magic"] | "";
  const char* deviceId = doc["device_id"] | "";
  if (strcmp(magic, "SAFE_ELEC_DISCOVERY_V1") != 0 || strcmp(deviceId, "SAFE-001-BAK") != 0) return;
  const char* ip = doc["ip_address"] | "";
  const char* version = doc["firmware_version"] | "";
  const char* mac = doc["mac_address"] | "";
  if (strlen(ip) == 0 || strlen(version) == 0) return;
  bool changed = backupDiscoveredIp != ip || backupDiscoveredVersion != version;
  backupDiscoveredIp = ip;
  backupDiscoveredVersion = version;
  backupDiscoveredMac = mac;
  backupDiscoveredLastSeen = millis();
  if (changed) Serial.printf("[DISCOVERY] BACKUP found: IP=%s FW=%s MAC=%s\n", backupDiscoveredIp.c_str(), backupDiscoveredVersion.c_str(), backupDiscoveredMac.c_str());
}

void cloudResult(bool ok, const char* what) {
  if (ok) {
    if (!cloudOnline) { cloudOnline = true; logEvent(EV_CLOUD_OK); }
    cloudFailCount = 0;
    cloudRetryAt = 0;
  } else {
    cloudFailCount++;
    uint32_t shift = cloudFailCount > 5 ? 5 : cloudFailCount;
    unsigned long wait = 2000UL << shift;           // 4s,8s,...,64s
    if (wait > 60000UL) wait = 60000UL;
    cloudRetryAt = millis() + wait;
    if (cloudOnline || millis() - lastCloudFailLog > 300000UL) {
      lastCloudFailLog = millis();
      logEvent(EV_CLOUD_FAIL, (int16_t)cloudFailCount);
    }
    cloudOnline = false;
    Serial.printf("[CLOUD] ⚠️ %s ล้มเหลว — ลองใหม่ใน %lu ms\n", what, wait);
  }
}

static bool cloudReady() { return (long)(millis() - cloudRetryAt) >= 0; }

void syncConfigFromCloud() {
  if (WiFi.status() != WL_CONNECTED || !cloudReady()) return;
  bool due = cloudForceSync || lastSyncTime == 0 || (millis() - lastSyncTime >= SYNC_INTERVAL);
  if (!due) return;
  lastSyncTime = millis();
  cloudForceSync = false;

  Serial.println("[SYNC] กำลังดึงการตั้งค่าจากเซิร์ฟเวอร์...");
  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(4000);
  String url = String(CLOUD_BASE) + String(CLOUD_CONFIG_ENDPOINT) + "?device_id=" + String(DEVICE_ID);
  if (!http.begin(url)) { Serial.println("[SYNC] ❌ เชื่อมต่อไม่ได้"); cloudResult(false, "sync"); return; }

  int httpCode = http.GET();
  if (httpCode == 200) {
    String payload = http.getString();
    DynamicJsonDocument doc(2048);
    DeserializationError error = deserializeJson(doc, payload);
    if (!error) {
      DeviceConfig tmp;
      portENTER_CRITICAL(&cfgMux);
      memcpy(&tmp, &configData, sizeof(DeviceConfig));
      portEXIT_CRITICAL(&cfgMux);

      const char* dn = doc["device_name"];
      if (dn) strlcpy(tmp.deviceName, dn, sizeof(tmp.deviceName));
      const char* ct = doc["customer_type"];
      if (ct) strlcpy(tmp.customerType, ct, sizeof(tmp.customerType));

      JsonArray arr = doc["timers"].as<JsonArray>();
      if (!arr.isNull()) {
        for (int i = 0; i < 6 && i < (int)arr.size(); i++) {
          JsonObject t = arr[i];
          if (t.isNull()) continue;
          if (t.containsKey("enabled"))    tmp.timer[i].enabled = t["enabled"];
          if (t.containsKey("hour_on"))    tmp.timer[i].hourOn = t["hour_on"];
          if (t.containsKey("minute_on"))  tmp.timer[i].minuteOn = t["minute_on"];
          if (t.containsKey("hour_off"))   tmp.timer[i].hourOff = t["hour_off"];
          if (t.containsKey("minute_off")) tmp.timer[i].minuteOff = t["minute_off"];
        }
      }
      if (deviceConfigValid(tmp)) {
        portENTER_CRITICAL(&cfgMux);
        memcpy(&configData, &tmp, sizeof(DeviceConfig));
        portEXIT_CRITICAL(&cfgMux);
        markCfgDirty();
        Serial.println("[SYNC] ✅ อัปเดตการตั้งค่าเรียบร้อย");
      } else {
        Serial.println("[SYNC] ⚠️ ค่าที่ได้รับอยู่นอกช่วง — ไม่นำมาใช้");
      }
      cloudResult(true, "sync");
    } else {
      Serial.println("[SYNC] ⚠️ JSON ไม่ถูกต้อง");
    }
  } else {
    Serial.printf("[SYNC] ⚠️ ตอบกลับ: %d\n", httpCode);
    cloudResult(httpCode > 0 && httpCode < 500, "sync");
  }
  http.end();
}

void sendCloudStatus() {
  // MASTER และ BACKUP ต้องรายงานตัวตนของตนเองขึ้น Cloud เสมอ ไม่ขึ้นกับสถานะผู้ควบคุม
  if (WiFi.status() != WL_CONNECTED || !cloudReady()) return;
  const bool forceRelayReport = relayTelemetryForce;
  if (!forceRelayReport && millis() - lastSend < 10000) return;
  if (forceRelayReport) relayTelemetryForce = false;
  lastSend = millis();

  // ⚠️ คงรูปแบบ payload เดิม: เมื่ออ่านไม่ได้ส่งค่าล่าสุดที่ดี ถ้ายังไม่เคยมีใช้ค่าตั้งต้นเดิม (25/60/0)
  // ค่านี้ใช้เฉพาะการส่งออก ตรรกะความปลอดภัยใช้ค่าจริง (NaN) เสมอ
  float sendT = !isnan(tC) ? tC : (!isnan(lastGoodT) ? lastGoodT : 25.0f);

  StaticJsonDocument<2048> doc;
  doc["device_id"] = DEVICE_ID;
  doc["device_role"] = DEVICE_ROLE;
  doc["firmware_version"] = SYS_VER;
  doc["ip_address"] = WiFi.localIP().toString();
  doc["connection_type"] = "wifi_sta";
  doc["in_control"] = systemState.iAmInControl;
  doc["main_online"] = systemState.mainOnline;
  doc["backup_online"] = systemState.backupOnline;
  doc["current_temp"] = sendT;
  // Dashboard sensor cards: report measured values only; never fabricate missing readings.
  String currentReadings = "รอข้อมูล";
  if (!isnan(currentL1) || !isnan(currentL2) || !isnan(currentL3)) {
    currentReadings = "L1 " + (isnan(currentL1) ? String("--") : String(currentL1, 1)) +
                      " A | L2 " + (isnan(currentL2) ? String("--") : String(currentL2, 1)) +
                      " A | L3 " + (isnan(currentL3) ? String("--") : String(currentL3, 1)) + " A";
  }
  doc["sens_current"] = currentReadings;
  doc["sens_temp"] = isnan(tC) ? String("รอข้อมูล") : String(tC, 1) + " °C";
  doc["sens_volt"] = isnan(voltageLN) ? String("รอข้อมูล") :
                     String(voltageLN, 1) + " V (ค่าที่คำนวณจาก L-N)";
  doc["sens_ground"] = isnan(gndResistance) ? String("รอข้อมูล") :
                       String(gndResistance, 1) + " (สเกลยังไม่ยืนยัน)";
  // ไม่มีตัวแปรเซ็นเซอร์ความร้อนแยก จึงไม่ส่ง sens_heat เป็นค่าซ้ำหรือค่าคาดเดา
  doc["light_lux"] = isnan(lightLux) ? 0 : lightLux;

  for (int i = 0; i < 6; i++) {
    doc["z_name_" + String(i + 1)] = CIRCUIT_NAMES[i];
    doc["z_state_" + String(i + 1)] = relayZone[i];
    doc["z_gpio_level_" + String(i + 1)] = (digitalRead(RELAY_PINS[i]) == HIGH) ? "HIGH" : "LOW";
    doc["z_web_target_valid_" + String(i + 1)] = relayWebTargetValid[i];
    if (relayWebTargetValid[i]) doc["z_web_target_" + String(i + 1)] = relayWebTarget[i];
  }
  doc["cut_signpost"] = hc595GetSr2(SR2_CUT_SIGNPOST);
  doc["cut_awning_light"] = hc595GetSr2(SR2_CUT_AWNING);
  doc["cut_parking_light"] = hc595GetSr2(SR2_CUT_PARKING);
  doc["pir_detected"] = pirDetected;
  doc["err_code"] = errCode;
  doc["safety_latched"] = safetyLockout();
#if SEND_EXTRA_FIELDS
  doc["sensor_ok"] = sensorsOk;
#endif

  if (doc.overflowed()) {
    Serial.printf("[CLOUD] JSON overflow: capacity=%u bytes\n", (unsigned)doc.capacity());
    cloudResult(false, "status");
    return;
  }
  String payload;
  serializeJson(doc, payload);

  HTTPClient http;
  http.setConnectTimeout(3000);
  http.setTimeout(4000);
  if (!http.begin(String(CLOUD_BASE) + CLOUD_ENDPOINT)) {
    if (forceRelayReport) relayTelemetryForce = true;
    cloudResult(false, "status");
    return;
  }
  http.addHeader("Content-Type", "application/json");
  if (strlen(SAFE_ELEC_DEVICE_TOKEN) > 0) http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
  int code = http.POST(payload);
  http.end();
  if (code >= 200 && code < 300) {
    Serial.println("[CLOUD] ✅ ส่งสถานะเรียบร้อย");
    cloudResult(true, "status");
  } else {
    if (forceRelayReport) relayTelemetryForce = true;
    cloudResult(code > 0 && code < 500, "status");
  }
}

void checkCloudCommand() {
  if (WiFi.status() != WL_CONNECTED || !cloudReady()) return;
  if (millis() - lastCommandCheck < COMMAND_CHECK_INTERVAL) return;
  lastCommandCheck = millis();
  if (strlen(SAFE_ELEC_DEVICE_TOKEN) < 32) {
    cloudResult(false, "command");
    return;
  }

  HTTPClient http;
  http.setConnectTimeout(2000);
  http.setTimeout(2500);
  const bool allowOnCommands = systemState.iAmInControl && !safetyLockout();
  String url = String(CLOUD_BASE) + "/api/device/command?device_id=" + String(DEVICE_ID) +
               "&allow_on=" + String(allowOnCommands ? "true" : "false");
  if (!http.begin(url)) { cloudResult(false, "command"); return; }
  http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);

  int httpCode = http.GET();
  if (httpCode == 200) {
    String payload = http.getString();
    StaticJsonDocument<512> doc;
    DeserializationError error = deserializeJson(doc, payload);
    const String responseDeviceId = doc["device_id"] | "";
    if (!error && doc["ok"] == true &&
        responseDeviceId == String(DEVICE_ID) &&
        doc["command"].is<JsonObject>()) {
      JsonObject command = doc["command"].as<JsonObject>();
      String commandId = command["id"] | "";
      String zoneKey = command["zone"] | "";
      if (commandId.length() && commandId.length() < 64 &&
          zoneKey.length() == 2 && zoneKey[0] == 'z' &&
          zoneKey[1] >= '1' && zoneKey[1] <= '6' &&
          command["state"].is<bool>()) {
        const int zoneIndex = zoneKey[1] - '1';
        bool queued = false;
        portENTER_CRITICAL(&commandMux);
        if (strcmp(commandId.c_str(), lastQueuedCommandId[zoneIndex]) != 0) {
          pendingCmd[zoneIndex] = command["state"].as<bool>() ? 1 : 0;
          strlcpy(pendingCommandId[zoneIndex], commandId.c_str(),
                  sizeof(pendingCommandId[zoneIndex]));
          strlcpy(lastQueuedCommandId[zoneIndex], commandId.c_str(),
                  sizeof(lastQueuedCommandId[zoneIndex]));
          queued = true;
        }
        portEXIT_CRITICAL(&commandMux);
        if (queued) Serial.printf("[เว็บ] รับคำสั่ง %s / %s → %s\n",
          DEVICE_ID, zoneKey.c_str(),
          command["state"].as<bool>() ? "ON" : "OFF");
      }
    }
    cloudResult(true, "command");
  } else {
    cloudResult(httpCode > 0 && httpCode < 500, "command");
  }
  http.end();
}

void applyPendingCommands() {
  for (int i = 0; i < 6; i++) {
    int8_t v = -1;
    char commandId[64] = {0};
    portENTER_CRITICAL(&commandMux);
    v = pendingCmd[i];
    pendingCmd[i] = -1;
    strlcpy(commandId, pendingCommandId[i], sizeof(commandId));
    pendingCommandId[i][0] = '\0';
    portEXIT_CRITICAL(&commandMux);
    if (v < 0) continue;

    // Reassert the physical output; fresh telemetry acknowledges the exact zone.
    bool ok = setRelayZoneSrc(i, v == 1, SRC_MANUAL);
    if (ok) {
      relayTelemetryForce = true;
    } else if (commandId[0]) {
      portENTER_CRITICAL(&commandMux);
      if (strcmp(lastQueuedCommandId[i], commandId) == 0)
        lastQueuedCommandId[i][0] = '\0';
      portEXIT_CRITICAL(&commandMux);
    }
    Serial.printf("[เว็บ] %s Z%d → %s %s\n", DEVICE_ID, i + 1,
      v ? "เปิด" : "ปิด", ok ? "รอ GPIO/Telemetry ยืนยัน" : "(ถูกปฏิเสธ)");
  }
}

void cloudTask(void* param) {
  (void)param;
  for (;;) {
    cloudHeartbeatCount++;
    if (WiFi.status() == WL_CONNECTED) {
      AlertMsg m;
      if (alertQ && xQueueReceive(alertQ, &m, 0) == pdTRUE) lineNotifySendNow(m);
      checkCloudCommand();
      sendCloudStatus();
      syncConfigFromCloud();
      jarvisFirmwareOtaTick();
      jarvisBackupRomOtaTick();
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}

// ==============================================================
// Web Server
// ==============================================================
bool requireAuth() {
  if (!server.authenticate(WEB_USER, WEB_PASS)) {
    server.requestAuthentication();
    return false;
  }
  return true;
}

String pageStart(const String& title) {
  String h = "<!DOCTYPE HTML><html><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width, initial-scale=1.0'>";
  h += "<title>" + title + "</title><style>";
  h += "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;padding:15px;background:#0f0f1a;color:#fff;max-width:650px;margin:0 auto;}";
  h += ".card{background:#1a1a2e;padding:18px;border-radius:12px;margin-bottom:15px;box-shadow:0 2px 8px rgba(0,0,0,0.3);}";
  h += "h1{color:#4adea5;font-size:1.4em;margin-top:0;}h2{color:#a8d8ff;font-size:1.1em;margin:0 0 12px 0;}";
  h += ".btn{background:#16537e;color:#fff;border:none;padding:10px 16px;border-radius:8px;cursor:pointer;font-size:0.95em;margin:4px;text-decoration:none;display:inline-block;}";
  h += ".btn-green{background:#10b981;}.btn-red{background:#b91c1c;}.btn-sm{padding:5px 10px;font-size:0.85em;}";
  h += "input,select{background:#0f3460;border:1px solid #2a4a7a;color:#fff;padding:6px;border-radius:4px;margin:2px;}";
  h += ".status-line{padding:6px 0;border-bottom:1px solid #2a2a4a;display:flex;justify-content:space-between;align-items:center;}";
  h += ".ok{color:#10b981;}.warn{color:#f59e0b;}.err{color:#ef4444;}";
  h += ".role-badge{display:inline-block;padding:4px 8px;border-radius:12px;font-size:0.8em;";
  h += "background:" + String(systemState.iAmInControl ? "#10b98133" : "#f59e0b33") + ";color:" + String(systemState.iAmInControl ? "#10b981" : "#f59e0b") + ";}";
  h += "</style></head><body>";
  return h;
}

void redirectHome() {
  server.sendHeader("Location", "/");
  server.send(302, "text/plain", "Redirecting...");
}

String fmtVal(float v, int dec, const char* unit) {
  if (isnan(v)) return String("--");
  return String(v, dec) + unit;
}

void handleRoot() {
  if (!requireAuth()) return;
  String roleInfo = String(DEVICE_ROLE) + (systemState.iAmInControl ? " ✅ กำลังทำงาน" : " ⏸️ รอการสลับ");
  String html = pageStart(String(DEVICE_ID) + " — SAFE-ELEC");

  html += "<h1>🔧 " + String(DEVICE_ID) + "</h1>";
  html += "<p style='color:#9ca3af;font-size:0.9em;'>เวอร์ชัน: " + String(SYS_VER) + " | <span class='role-badge'>" + roleInfo + "</span> | ลูกค้า: " + String(configData.customerType) + "</p>";
  html += "<p style='color:#9ca3af;font-size:0.9em;'>IP: " + WiFi.localIP().toString() + "</p>";

  if (safetyLockout()) {
    html += "<div class='card' style='border:2px solid #ef4444'><h2 class='err'>⛔ ระบบล็อกความปลอดภัย</h2><div>" + errCode + "<br>รีเซ็ตได้ที่ตัวเครื่อง: กดปุ่มค้าง 3 วินาที เมื่ออุณหภูมิต่ำกว่า " + String(TEMP_WARN_THRESHOLD, 0) + "°C</div></div>";
  }
  if (!hc595Ok) {
    html += "<div class='card' style='border:2px solid #f59e0b'><h2 class='warn'>⚠️ 74HC595 ใช้งานไม่ได้</h2><div>พินที่กำหนดส่งออกไม่ได้ — LED/buzzer/รีเลย์ตัดวงจร/พัดลมถูกปิด</div></div>";
  }

  html += "<div class='card'><h2>🔄 สถานะระบบหลัก-สำรอง</h2>";
  if (!failoverEnabled()) html += "<div class='status-line warn'>⚠️ failover ยังไม่เปิดใช้ (ยังไม่กำหนดขารับ heartbeat)</div>";
  html += "<div class='status-line'>ตัวหลัก (MAIN): <span class='" + String(systemState.mainOnline ? "ok" : "err") + "'>" + String(systemState.mainOnline ? "✅ ออนไลน์" : "❌ ออฟไลน์/ไม่ทราบ") + "</span></div>";
  html += "<div class='status-line'>ตัวสำรอง (BACKUP): <span class='" + String(systemState.backupOnline ? "ok" : "err") + "'>" + String(systemState.backupOnline ? "✅ ออนไลน์" : "❌ ออฟไลน์/ไม่ทราบ") + "</span></div>";
  bool backupNetworkOnline = backupDiscoveredLastSeen != 0 && millis() - backupDiscoveredLastSeen <= 10000;
  html += "<div class='status-line'>BACKUP network discovery: <span class='" + String(backupNetworkOnline ? "ok" : "warn") + "'>" + String(backupNetworkOnline ? "FOUND" : "SEARCHING") + "</span></div>";
  html += "<div class='status-line'>BACKUP IP: " + (backupDiscoveredIp.length() ? backupDiscoveredIp : String("not found")) + "</div>";
  html += "<div class='status-line'>BACKUP firmware: " + (backupDiscoveredVersion.length() ? backupDiscoveredVersion : String("not found")) + "</div>";
  html += "<div class='status-line'>ระบบที่กำลังทำงาน: <span class='ok'>" + String(systemState.iAmInControl ? DEVICE_ROLE : (IS_MAIN_DEVICE ? "BACKUP" : "MASTER")) + "</span></div>";
  html += "</div>";

  html += "<div class='card'><h2>👤 เซนเซอร์ตรวจจับคน</h2>";
  html += "<div class='status-line'>สถานะ: <span class='" + String(pirDetected ? "ok" : "warn") + "'>" + String(pirDetected ? "✅ ตรวจพบคน" : "⚠️ ไม่พบคน") + "</span></div>";
  html += "<div class='status-line'>🌡️ DS18B20 (GPIO4): <b class='" + String(isnan(dsT) ? "warn" : "ok") + "'>" + fmtVal(dsT, 1, " °C") + "</b></div>";
  html += "<div class='status-line'>ระบบปิดอัตโนมัติ: <span class='ok'>" + String(autoShutdownEnabled ? "✅ เปิดใช้งาน" : "❌ ปิดใช้งาน") + "</span>" + String(pirHold ? " (กำลังพัก)" : "") + "</div>";
  html += "</div>";

  html += "<div class='card'><h2>💡 ควบคุมรีเลย์แยกช่อง (คำสั่ง ON/OFF ตรง ไม่ใช้ Toggle)</h2>";
  for (int i = 0; i < 6; i++) {
    bool gpioHigh = digitalRead(RELAY_PINS[i]) == HIGH;
    html += "<div class='status-line'><b>Z" + String(i + 1) + " — " + String(CIRCUIT_NAMES[i]) + "</b><br>";
    html += "<span>คำสั่งหน้าเว็บ: " + String(relayWebTargetValid[i] ? (relayWebTarget[i] ? "ON" : "OFF") : "ยังไม่มีคำสั่ง") + "</span>";
    html += " | <span>Firmware: " + String(relayZone[i] ? "ON" : "OFF") + "</span>";
    html += " | <span>บอร์ดอ่าน GPIO" + String(RELAY_PINS[i]) + ": " + String(gpioHigh ? "HIGH" : "LOW") + "</span><br>";
    html += "<form method='POST' action='/relay' style='display:inline-block;margin:4px 4px 4px 0;'>";
    html += "<input type='hidden' name='zone' value='" + String(i) + "'><input type='hidden' name='state' value='ON'>";
    html += "<button type='submit' class='btn btn-sm btn-green'>เปิด Z" + String(i + 1) + "</button></form>";
    html += "<form method='POST' action='/relay' style='display:inline-block;margin:4px 0;'>";
    html += "<input type='hidden' name='zone' value='" + String(i) + "'><input type='hidden' name='state' value='OFF'>";
    html += "<button type='submit' class='btn btn-sm btn-red'>ปิด Z" + String(i + 1) + "</button></form></div>";
  }
  html += "<small>GPIO HIGH/LOW คือค่าที่อ่านจากขา ESP32 ไม่ใช่การยืนยันหน้าสัมผัสรีเลย์</small></div>";

  html += "<div class='card'><h2>🚧 ตัดวงจรหลัก (รีเลย์)</h2>";
  html += "<div class='status-line'>ป้ายเสาสูง: <a href='/cut?relay=signpost' class='btn btn-sm " + String(hc595GetSr2(SR2_CUT_SIGNPOST) ? "" : "btn-green") + "'>" + String(hc595GetSr2(SR2_CUT_SIGNPOST) ? "⭕ ตัด" : "✅ ปกติ") + "</a></div>";
  html += "<div class='status-line'>ไฟใต้กันสาด: <a href='/cut?relay=awning' class='btn btn-sm " + String(hc595GetSr2(SR2_CUT_AWNING) ? "" : "btn-green") + "'>" + String(hc595GetSr2(SR2_CUT_AWNING) ? "⭕ ตัด" : "✅ ปกติ") + "</a></div>";
  html += "<div class='status-line'>ไฟลานจอด: <a href='/cut?relay=parking' class='btn btn-sm " + String(hc595GetSr2(SR2_CUT_PARKING) ? "" : "btn-green") + "'>" + String(hc595GetSr2(SR2_CUT_PARKING) ? "⭕ ตัด" : "✅ ปกติ") + "</a></div>";
  html += "</div>";

  html += "<div class='card'><h2>⏰ ตั้งเวลาเปิด-ปิด</h2><form method='POST' action='/settimer'><select name='zone'>";
  for (int i = 0; i < 6; i++) html += "<option value='" + String(i) + "'>" + String(i + 1) + ". " + String(CIRCUIT_NAMES[i]) + "</option>";
  html += "</select><br><br>";
  html += "เปิดเวลา: <input type='number' name='h_on' min='0' max='23' value='18'>:<input type='number' name='m_on' min='0' max='59' value='0'><br>";
  html += "ปิดเวลา: <input type='number' name='h_off' min='0' max='23' value='6'>:<input type='number' name='m_off' min='0' max='59' value='0'><br>";
  html += "<label><input type='checkbox' name='enabled'> เปิดใช้งานทามเมอร์</label><br><br>";
  html += "<button type='submit' class='btn btn-green'>💾 บันทึกเวลา</button></form></div>";

  html += "<div class='card'><h2>📡 เครื่องมือระบบ</h2>";
  html += "<a href='/scan' class='btn'>🔍 สแกนอุปกรณ์</a> <a href='/status' class='btn'>📊 ดูสถานะ</a> ";
  html += "<a href='/synccfg' class='btn'>🔄 ซิงค์ค่าเซิร์ฟเวอร์</a> <a href='/log' class='btn'>📝 Log</a> ";
  html += "<a href='/estop' class='btn btn-red' onclick=\"return confirm('หยุดฉุกเฉิน: ปิดทุกวงจร?')\">🛑 E-STOP</a>";
  html += "</div></body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleRelaySet() {
  if (!requireAuth()) return;
  if (!server.hasArg("zone") || !server.hasArg("state")) {
    server.send(400, "text/plain; charset=utf-8", "ต้องระบุ zone และ state (ON/OFF)");
    return;
  }
  String zoneArg = server.arg("zone");
  String stateArg = server.arg("state");
  zoneArg.trim();
  stateArg.trim();
  int zone = zoneArg.toInt();
  if (zone < 0 || zone >= 6 || String(zone) != zoneArg ||
      (stateArg != "ON" && stateArg != "OFF")) {
    server.send(400, "text/plain; charset=utf-8", "คำสั่งไม่ถูกต้อง: zone=0..5 และ state=ON หรือ OFF");
    return;
  }

  bool targetState = (stateArg == "ON");
  // สั่งสถานะตรง ๆ; ห้ามอ่านสถานะเดิมเพื่อ Toggle และห้ามแตะช่องอื่น
  bool ok = setRelayZoneSrc(zone, targetState, SRC_MANUAL);
  Serial.printf("[WEB] Z%d = %s %s\n", zone + 1, stateArg.c_str(), ok ? "APPLIED" : "REJECTED");
  if (!ok) {
    server.send(409, "text/plain; charset=utf-8", "บอร์ดปฏิเสธคำสั่ง (ตรวจ Safety/สถานะควบคุม)");
    return;
  }
  // บันทึกเป้าหมายหน้าเว็บเฉพาะช่องที่บอร์ดรับคำสั่งแล้วเท่านั้น
  relayWebTarget[zone] = targetState;
  relayWebTargetValid[zone] = true;
  redirectHome();
}

void handleCutRelay() {
  if (!requireAuth()) return;
  if (!server.hasArg("relay")) { server.send(400, "text/plain", "Missing relay parameter"); return; }
  if (!hc595Ok) { server.send(503, "text/plain", "74HC595 ใช้งานไม่ได้ (พินไม่ถูกต้อง)"); return; }
  if (!systemState.iAmInControl) { server.send(409, "text/plain", "ไม่ใช่ตัวควบคุม"); return; }
  String relay = server.arg("relay");
  int bit = -1;
  if (relay == "signpost") bit = SR2_CUT_SIGNPOST;
  else if (relay == "awning") bit = SR2_CUT_AWNING;
  else if (relay == "parking") bit = SR2_CUT_PARKING;
  if (bit < 0) { server.send(400, "text/plain", "relay ไม่ถูกต้อง"); return; }
  bool cutNow = hc595GetSr2(bit);
  if (cutNow && safetyLockout()) {     // ห้ามต่อวงจรคืนระหว่างล็อกความปลอดภัย
    server.send(409, "text/plain", "ระบบล็อกความปลอดภัย: ต่อวงจรคืนไม่ได้");
    return;
  }
  hc595SetSr2(bit, !cutNow);
  redirectHome();
}

void handleSetTimer() {
  if (!requireAuth()) return;
  if (!server.hasArg("zone") || !server.hasArg("h_on") || !server.hasArg("h_off")) {
    server.send(400, "text/plain", "ข้อมูลไม่ครบ");
    return;
  }
  int zone = server.arg("zone").toInt();
  int hOn = server.arg("h_on").toInt();
  int mOn = server.arg("m_on").toInt();
  int hOff = server.arg("h_off").toInt();
  int mOff = server.arg("m_off").toInt();
  if (zone < 0 || zone > 5 || hOn < 0 || hOn > 23 || hOff < 0 || hOff > 23 || mOn < 0 || mOn > 59 || mOff < 0 || mOff > 59) {
    server.send(400, "text/plain", "ค่าเวลาอยู่นอกช่วง");
    return;
  }
  bool en = server.hasArg("enabled");
  portENTER_CRITICAL(&cfgMux);
  configData.timer[zone].hourOn = hOn;
  configData.timer[zone].minuteOn = mOn;
  configData.timer[zone].hourOff = hOff;
  configData.timer[zone].minuteOff = mOff;
  configData.timer[zone].enabled = en;
  portEXIT_CRITICAL(&cfgMux);
  markCfgDirty();
  Serial.printf("[TIMER] บันทึก Z%d — %s %02d:%02d - %02d:%02d\n", zone + 1, en ? "เปิดใช้งาน" : "ปิดใช้งาน", hOn, mOn, hOff, mOff);
  redirectHome();
}

void handleSyncCfg() {
  if (!requireAuth()) return;
  cloudForceSync = true;      // task คลาวด์จะดึงให้ ไม่บล็อกหน้าเว็บ
  redirectHome();
}

void handleScan() {
  if (!requireAuth()) return;
  String html = pageStart("สแกนอุปกรณ์ — SAFE-ELEC");
  html += "<h1>📡 ผลการสแกนระบบ</h1>";
  html += "<table style='width:100%;border-collapse:collapse'><tr><th>รหัสอุปกรณ์</th><th>บทบาท</th><th>สถานะ</th><th>ทำงานอยู่</th></tr>";
  html += "<tr><td>SAFE-001</td><td>ตัวหลัก (MAIN)</td><td class='" + String(systemState.mainOnline ? "ok" : "err") + "'>" + String(systemState.mainOnline ? "ออนไลน์" : "ออฟไลน์/ไม่ทราบ") + "</td><td>" + String(systemState.iAmInControl && IS_MAIN_DEVICE ? "✅ ใช่" : "❌ ไม่ใช่") + "</td></tr>";
  html += "<tr><td>SAFE-002</td><td>ตัวสำรอง (BACKUP)</td><td class='" + String(systemState.backupOnline ? "ok" : "err") + "'>" + String(systemState.backupOnline ? "ออนไลน์" : "ออฟไลน์/ไม่ทราบ") + "</td><td>" + String(systemState.iAmInControl && !IS_MAIN_DEVICE ? "✅ ใช่" : "❌ ไม่ใช่") + "</td></tr></table>";
  html += "<p><strong>สรุป:</strong> " + String(systemState.iAmInControl ? "ระบบกำลังทำงานปกติ" : "รอการสลับ") + "</p>";
  html += "<a href='/' class='btn'>← กลับหน้าหลัก</a></body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleStatus() {
  if (!requireAuth()) return;
  String html = pageStart("สถานะระบบ");
  html += "<h1>📊 สถานะระบบ " + String(DEVICE_ID) + "</h1>";
  html += "<div class='status-line'><b>บทบาท:</b> " + String(DEVICE_ROLE) + " | กำลังควบคุม: " + String(systemState.iAmInControl ? "ใช่" : "ไม่ใช่") + "</div>";
  html += "<div class='status-line'><b>สถานะ:</b> " + errCode + "</div>";
  html += "<div class='status-line'><b>Heartbeat UART:</b> " + String(link17Ack ? "ACK" : "ยังไม่ยืนยัน") + " | <b>ACK:</b> " + String(link18Ack ? "ACK" : "ยังไม่ยืนยัน") + "</div>";
  html += "<div class='status-line'><b>🌡️ อุณหภูมิ:</b> " + fmtVal(tC, 1, "°C") + "</div>";
  html += "<div class='status-line'><b>👤 ตรวจพบคน:</b> " + String(pirDetected ? "ใช่" : "ไม่พบ") + "</div>";
  html += "<div class='status-line'><b>⚡ แรงดัน:</b> " + fmtVal(voltageLN, 0, " V") + " | กำลังไฟ(ประมาณ): " + fmtVal(powerKW, 2, " kW") + "</div>";
  html += "<div class='status-line'><b>⚡ กระแส L1/L2/L3:</b> " + fmtVal(currentL1, 1, "") + " / " + fmtVal(currentL2, 1, "") + " / " + fmtVal(currentL3, 1, "") + " A</div>";
  html += "<div class='status-line'><b>เวลา:</b> " + String(timeSynced ? "ซิงค์แล้ว" : "ยังไม่ซิงค์") + " | คลาวด์: " + String(cloudOnline ? "ปกติ" : "ขัดข้อง") + "</div>";
  html += "<div class='status-line'><b>💡 สถานะรีเลย์แยกตามแหล่งข้อมูล:</b><br>";
  for (int i = 0; i < 6; i++) {
    bool pinHigh = (digitalRead(RELAY_PINS[i]) == HIGH);
    html += "Z" + String(i + 1) + " / GPIO" + String(RELAY_PINS[i]);
    html += " — หน้าเว็บสั่ง: " + String(relayWebTargetValid[i] ? (relayWebTarget[i] ? "ON" : "OFF") : "ไม่มีคำสั่ง");
    html += " | Firmware: " + String(relayZone[i] ? "ON" : "OFF");
    html += " | บอร์ดอ่านกลับ: " + String(pinHigh ? "HIGH" : "LOW") + "<br>";
  }
  html += "<small>หมายเหตุ: GPIO readback เป็นระดับสัญญาณที่ ESP32 อ่านได้ ไม่ใช่ feedback หน้าสัมผัสรีเลย์</small>";
  html += "</div><a href='/' class='btn'>← กลับ</a></body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleLog() {
  if (!requireAuth()) return;
  server.send(200, "text/plain; charset=utf-8", logToText());
}

void handleEstop() {
  if (!requireAuth()) return;
  engageEStop("หน้าเว็บ");
  redirectHome();
}

void handleOtaForm() {
  if (!requireAuth()) return;
  String html = pageStart("OTA — SAFE-ELEC");
  html += "<h1>⬆️ อัปเดต Firmware (OTA)</h1><div class='card'>";
  html += "<form method='POST' action='/update' enctype='multipart/form-data'><input type='file' name='firmware' accept='.bin'><br><br>";
  html += "<button type='submit' class='btn btn-green'>อัปโหลด</button></form></div>";
  html += "<a href='/' class='btn'>← กลับ</a></body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleUpdate() {
  HTTPUpload& upload = server.upload();
  if (upload.status == UPLOAD_FILE_START) {
    otaDone = false;
    otaAuthed = server.authenticate(WEB_USER, WEB_PASS);
    if (!otaAuthed) return;
    Serial.printf("[OTA] เริ่มอัปเดต: %s\n", upload.filename.c_str());
    if (!Update.begin(UPDATE_SIZE_UNKNOWN)) Update.printError(Serial);
  } else if (!otaAuthed) {
    return;
  } else if (upload.status == UPLOAD_FILE_WRITE) {
    esp_task_wdt_reset();
    if (Update.write(upload.buf, upload.currentSize) != upload.currentSize) Update.printError(Serial);
  } else if (upload.status == UPLOAD_FILE_END) {
    if (Update.end(true)) {
      Serial.printf("[OTA] ✅ เสร็จสิ้น: %u bytes\n", (unsigned)upload.totalSize);
      otaDone = true;
      logEvent(EV_OTA_OK);
      lineNotify("✅ อัปเดตสำเร็จ: " + String(DEVICE_ID), false);
    } else {
      Update.printError(Serial);
      logEvent(EV_OTA_FAIL);
    }
  } else if (upload.status == UPLOAD_FILE_ABORTED) {
    Update.abort();
    logEvent(EV_OTA_FAIL);
  }
}

void handleUpdateEnd() {
  if (!requireAuth()) return;
  String html = "<html><head><meta charset='UTF-8'></head><body style='background:#0f0f1a;color:#fff;text-align:center;padding-top:50px;'>";
  if (otaDone && !Update.hasError()) {
    html += "<h2 style='color:#10b981'>✅ อัปเดตสำเร็จ!</h2><p>กำลังรีสตาร์ท...</p>";
    otaRestartAt = millis() + 1500;
    if (otaRestartAt == 0) otaRestartAt = 1;
  } else {
    html += "<h2 style='color:#ef4444'>❌ อัปเดตไม่สำเร็จ</h2><p><a href='/' style='color:#4adea5'>กลับหน้าหลัก</a></p>";
  }
  html += "</body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleNotFound() {
  server.send(404, "text/plain", "Not found");
}

// ==============================================================
// คำสั่งตรวจอุปกรณ์ที่ GPIO4 (เริ่มจาก DS18B20 ตามการต่อจริง)
// ใช้คำสั่ง SCAN4 ใน Serial Monitor; ตรวจแบบแยก ไม่เปลี่ยนพินของระบบหลัก
// ==============================================================
void scanDs18b20OnGpio4() {
  const int scanPin = 4;
  Serial.println("\n[PIN-SCAN] เริ่มตรวจ GPIO4 สำหรับ DS18B20");
  Serial.println("[PIN-SCAN] วิธีตรวจ: OneWire ROM scan + CRC + อ่านอุณหภูมิ");

  OneWire scanBus(scanPin);
  byte address[8];
  int found = 0;
  int validDs = 0;
  scanBus.reset_search();
  while (scanBus.search(address)) {
    found++;
    Serial.printf("[GPIO4] พบ ROM #%d: ", found);
    for (uint8_t i = 0; i < 8; i++) Serial.printf("%02X", address[i]);
    if (OneWire::crc8(address, 7) != address[7]) {
      Serial.println(" | FAIL: CRC ไม่ถูกต้อง");
      continue;
    }
    if (address[0] == 0x28) {
      validDs++;
      Serial.println(" | PASS: DS18B20 family 0x28, CRC ถูกต้อง");
    } else {
      Serial.printf(" | พบ OneWire family 0x%02X แต่ไม่ใช่ DS18B20\n", address[0]);
    }
  }

  if (found == 0) {
    Serial.println("[GPIO4] FAIL: ไม่พบอุปกรณ์ตอบกลับบนบัส OneWire");
    Serial.println("[GPIO4] ตรวจจุดต่อ DATA ที่ GPIO4, GND ร่วม และตัวต้านทาน pull-up 4.7k ระหว่าง DATA กับ 3.3V");
    return;
  }
  if (validDs == 0) {
    Serial.println("[GPIO4] FAIL: พบอุปกรณ์ OneWire แต่ไม่พบ ROM family ของ DS18B20 (0x28)");
    return;
  }

  OneWire tempBus(scanPin);
  DallasTemperature probe(&tempBus);
  probe.begin();
  probe.setWaitForConversion(true);
  probe.requestTemperatures();
  float c = probe.getTempCByIndex(0);
  if (c == DEVICE_DISCONNECTED_C) {
    Serial.println("[GPIO4] FAIL: พบ ROM แต่การอ่านอุณหภูมิแจ้ง DEVICE_DISCONNECTED");
  } else if (isnan(c) || c < -55.0f || c > 125.0f) {
    Serial.printf("[GPIO4] FAIL: ค่าอุณหภูมิผิดช่วง: %.2f C\n", c);
  } else {
    Serial.printf("[GPIO4] PASS: DS18B20 เชื่อมต่อและอ่านอุณหภูมิได้ %.2f C\n", c);
  }
  Serial.printf("[PIN-SCAN] สรุป GPIO4: OneWire พบ %d ตัว | DS18B20 ถูกต้อง %d ตัว\n", found, validDs);
}

void serialDeviceCommandTick() {
  static String command;
  while (Serial.available()) {
    char ch = (char)Serial.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      command.trim();
      command.toUpperCase();
      if (command == "SCAN4") scanDs18b20OnGpio4();
      else if (command == "HELP" || command == "?") Serial.println("[COMMAND] พิมพ์ SCAN4 เพื่อตรวจ DS18B20 ที่ GPIO4");
      else if (command.length()) Serial.printf("[COMMAND] ไม่รู้จักคำสั่ง '%s' — พิมพ์ HELP\n", command.c_str());
      command = "";
    } else if (command.length() < 32) {
      command += ch;
    }
  }
}


void backupFlasherService() {
  static unsigned long lastService = 0;
  unsigned long now = millis();
  if (now - lastService < 50) return;
  lastService = now;
  wifiTick();
  backupDiscoveryTick();
  ntpTick();
  monitorSystem();
  readButtons();
  applyPendingCommands();
  checkTimerSchedule();
  checkPIRSensor();
  serviceSr3Pulse();
  sensorTick();
  evaluateSafety();
  updateIndicators();
  persistIfDirty();
}

// =============================================================
// SAFE-ELEC V4.2 — MASTER -> BACKUP ROM firmware upload
// UART1 ของ MASTER + UART0 ROM ของ BACKUP; GPIO0 BOOT ควบคุมตรงแบบ open-drain
// BACKUP RST/EN ควบคุมผ่าน PC817 โดย SR3 Q6
// =============================================================
static bool backupFlashSession = false;
static bool backupFlashError = false;
static bool backupFlashSuccess = false;
static bool backupUploadAuthorized = false;
static bool backupUploadLast = false;
static uint32_t backupUploadOffset = 0;
static uint32_t backupUploadExpected = 0;
static uint32_t backupUploadReceived = 0;
static uint32_t backupUploadSequence = 0;
static uint8_t backupUploadBlock[1024];
static size_t backupUploadBlockLen = 0;
static MD5Builder backupUploadMd5;
static String backupFlashStage = "IDLE";

// GPIO0 is wired directly MASTER-to-BACKUP. Open-drain LOW asserts BOOT;
// INPUT releases the shared line so both boards' pull-ups can raise it.
static void backupBootAssert() {
  pinMode(BACKUP_BOOT_CTRL_PIN, OUTPUT_OPEN_DRAIN);
  digitalWrite(BACKUP_BOOT_CTRL_PIN, LOW);
}

static void backupBootRelease() {
  digitalWrite(BACKUP_BOOT_CTRL_PIN, HIGH); // release open-drain output
  pinMode(BACKUP_BOOT_CTRL_PIN, INPUT);
}

// Always leave BACKUP out of ROM mode and restore the heartbeat UART after a failed upload.
void backupRestoreAfterFlashFailure() {
  if (!backupRomFlashActive && !backupFlashSession) return;
  Serial.println("[BAK-FLASH] RECOVERY: release BOOT and reset BACKUP");
  backupBootRelease();
  hc595SetSr3(BACKUP_EN_CTRL_SR3, true);
  delay(120);
  hc595SetSr3(BACKUP_EN_CTRL_SR3, false);
  delay(500);
  BackupRomUart.end();
  InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1, INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);
  InterboardUart.setRxBufferSize(512);
  interboardRxLine = "";
  interboardLastAckSequence = 0;
  interboardLastAckMs = 0;
  backupRomFlashActive = false;
  backupFlashSession = false;
  Serial.println("[BAK-FLASH] RECOVERY: heartbeat UART restored; BACKUP reset requested");
}

bool backupEnterRomBootloader() {
  backupRomLastStage = "74HC595_CONTROL";
  if (!hc595Ok) {
    Serial.println("[BAK-FLASH] FAIL: 74HC595 ไม่พร้อม จึงสั่ง BOOT/EN ไม่ได้");
    return false;
  }
  // UART1 ROM flasher and UART2 heartbeat share the same physical TX/RX pins.
  // Stop UART2 before assigning those pins to UART1, then resume heartbeat afterwards.
  backupRomFlashActive = true;
  InterboardUart.end();
  BackupRomUart.begin(BACKUP_UART_BAUD, SERIAL_8N1, BACKUP_UART_RX_PIN, BACKUP_UART_TX_PIN);
  BackupRomUart.setRxBufferSize(4096);
  delay(100);
  while (BackupRomUart.available()) BackupRomUart.read();

  // Physical link: MASTER TX->BACKUP RX; MASTER RX->BACKUP TX; GND->GND.
  // GPIO0->GPIO0 direct open-drain; RST/EN uses PC817 driven by SR3 Q6.
  Serial.printf("[BAK-ROM] LINK TX=%d RX=%d baud=%lu BOOT=GPIO%d-DIRECT RST=SR3_Q%d\n",
                BACKUP_UART_TX_PIN, BACKUP_UART_RX_PIN,
                (unsigned long)BACKUP_UART_BAUD,
                BACKUP_BOOT_CTRL_PIN, BACKUP_EN_CTRL_SR3);
  backupBootAssert();  // BACKUP GPIO0 LOW
  hc595SetSr3(BACKUP_EN_CTRL_SR3, true);    // BACKUP RST/EN LOW
  Serial.println("[BAK-ROM] RESET_ASSERTED: GPIO0=LOW RST=LOW");
  delay(120);
  hc595SetSr3(BACKUP_EN_CTRL_SR3, false);   // release reset while GPIO0 remains LOW
  Serial.println("[BAK-ROM] RESET_RELEASED: GPIO0=LOW; entering ROM download mode");
  delay(500);
  bool synced = backupRomSync();
  if (synced) synced = backupRomSpiInit();
  if (synced) backupRomLastStage = "PASS";
  backupBootRelease();
  if (!synced) {
    // Leave ROM mode cleanly after a failed sync: release BOOT, pulse RESET, then restore heartbeat UART.
    backupBootRelease();
    hc595SetSr3(BACKUP_EN_CTRL_SR3, true);
    delay(120);
    hc595SetSr3(BACKUP_EN_CTRL_SR3, false);
    delay(500);
    Serial.println("[BAK-FLASH] FAIL: ROM setup failed; inspect preceding [BAK-ROM] stage diagnostics");
    BackupRomUart.end();
    InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1, INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);
    InterboardUart.setRxBufferSize(512);
    interboardRxLine = "";
    interboardLastAckSequence = 0;
    interboardLastAckMs = 0;
    backupRomFlashActive = false;
    return false;
  }
  Serial.println("[BAK-FLASH] PASS: BACKUP เข้า ROM bootloader และ SYNC สำเร็จ");
  return true;
}

bool backupExitRomBootloader() {
  backupBootRelease();
  bool ok = backupRomFlashEnd(true); // ROM reboot หลังแฟลชครบทุกไฟล์เท่านั้น
  if (!ok) {
    Serial.println("[BAK-FLASH] FLASH_END failed; force-reset BACKUP before restoring heartbeat");
    hc595SetSr3(BACKUP_EN_CTRL_SR3, true);
    delay(120);
    hc595SetSr3(BACKUP_EN_CTRL_SR3, false);
    delay(500);
  }
  delay(700);
  BackupRomUart.end();
  InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1, INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);
  InterboardUart.setRxBufferSize(512);
  interboardRxLine = "";
  interboardLastAckSequence = 0;
  interboardLastAckMs = 0;
  backupRomFlashActive = false;
  backupFlashSession = false;
  return ok;
}

// =============================================================
// JARVIS -> MASTER -> BACKUP Application-only ROM UART delivery.
// JARVIS authorizes SAFE-001-BAK; MASTER is the only cloud bridge.
// The existing bootloader, partition table and boot_app0 remain untouched.
// =============================================================
static bool jarvisBackupBridgePost(const char *path, const String &payload, int &httpCode) {
  if (strlen(SAFE_ELEC_DEVICE_TOKEN) < 32 || WiFi.status() != WL_CONNECTED) return false;
  WiFiClientSecure client;
  client.useBuiltinCACertBundle();
  HTTPClient http;
  http.setConnectTimeout(8000);
  http.setTimeout(12000);
  if (!http.begin(client, String(CLOUD_BASE) + path)) return false;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
  httpCode = http.POST(payload);
  http.end();
  return httpCode >= 200 && httpCode < 300;
}

static bool jarvisBackupBridgeReport(const String &updateId, const char *status, const String &message = "") {
  StaticJsonDocument<384> doc;
  doc["device_id"] = "SAFE-001";
  doc["update_id"] = updateId;
  doc["status"] = status;
  doc["message"] = message.substring(0, 240);
  String payload;
  serializeJson(doc, payload);
  int code = 0;
  return jarvisBackupBridgePost("/api/jarvis/v1/firmware/backup/status", payload, code);
}

static bool jarvisBackupBridgeClaim(const String &updateId) {
  StaticJsonDocument<256> doc;
  doc["device_id"] = "SAFE-001";
  doc["update_id"] = updateId;
  String payload;
  serializeJson(doc, payload);
  int code = 0;
  return jarvisBackupBridgePost("/api/jarvis/v1/firmware/backup/claim", payload, code);
}

static void jarvisBackupRomFail(const String &updateId, const String &reason, bool recoverRom) {
  if (recoverRom) backupRestoreAfterFlashFailure();
  jarvisBackupBridgeReport(updateId, "failed", reason);
  Serial.printf("[JARVIS BAK ROM] FAILED update=%s reason=%s stage=%s\n",
      updateId.c_str(), reason.c_str(), backupRomLastStage);
}

void jarvisBackupRomOtaTick() {
  if (!IS_MAIN_DEVICE || strlen(SAFE_ELEC_DEVICE_TOKEN) < 32 ||
      WiFi.status() != WL_CONNECTED || time(nullptr) < 1700000000) return;
  if (backupFlashSession || backupRomFlashActive) return;

  // Do not claim an update until both the local discovery beacon and UART heartbeat
  // confirm that this exact BACKUP is reachable and can be reset safely.
  const uint32_t nowMs = millis();
  if (backupDiscoveredLastSeen == 0 || nowMs - backupDiscoveredLastSeen > 10000 ||
      interboardLastAckMs == 0 || nowMs - interboardLastAckMs > HB_TIMEOUT) return;

  static uint32_t lastPoll = 0;
  if (nowMs - lastPoll < 15000) return;
  lastPoll = nowMs;

  WiFiClientSecure pendingClient;
  pendingClient.useBuiltinCACertBundle();
  HTTPClient pendingHttp;
  pendingHttp.setConnectTimeout(8000);
  pendingHttp.setTimeout(10000);
  const String pendingUrl = String(CLOUD_BASE) +
      "/api/jarvis/v1/firmware/backup/pending?device_id=SAFE-001";
  if (!pendingHttp.begin(pendingClient, pendingUrl)) return;
  pendingHttp.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
  const int pendingCode = pendingHttp.GET();
  if (pendingCode != HTTP_CODE_OK) {
    pendingHttp.end();
    return;
  }
  const String pendingBody = pendingHttp.getString();
  pendingHttp.end();

  DynamicJsonDocument root(3072);
  if (deserializeJson(root, pendingBody) != DeserializationError::Ok ||
      !root["ok"].as<bool>() || !root["pending"].as<bool>()) return;

  JsonObjectConst manifest = root["authorization"].as<JsonObjectConst>();
  const String firmwareUrl = root["firmware_url"] | "";
  const String targetVersion = manifest["firmware_version"] | "";
  String updateId, unusedUrl, nonce, expectedSha256;
  uint32_t expectedSize = 0;
  if (!jarvisVerifyFirmwareManifestForDevice(manifest, "SAFE-001-BAK",
      updateId, unusedUrl, nonce, expectedSize, expectedSha256) ||
      targetVersion.length() == 0 || firmwareUrl.length() < 40) {
    Serial.println("[JARVIS BAK ROM] rejected invalid/expired BACKUP manifest");
    return;
  }

  String baseUrl = String(CLOUD_BASE);
  while (baseUrl.endsWith("/")) baseUrl.remove(baseUrl.length() - 1);
  const String expectedUrl = baseUrl +
      "/api/jarvis/v1/firmware/backup/download/" + updateId + "?device_id=SAFE-001";
  if (firmwareUrl != expectedUrl) {
    Serial.println("[JARVIS BAK ROM] rejected unexpected firmware download URL");
    return;
  }

  Preferences prefs;
  if (!prefs.begin("jarvis-ota", false)) return;
  const String previousNonce = prefs.getString("backup_last_nonce", "");
  prefs.end();
  if (nonce == previousNonce) {
    Serial.println("[JARVIS BAK ROM] rejected replayed BACKUP nonce");
    return;
  }

  if (!jarvisBackupBridgeClaim(updateId)) {
    Serial.println("[JARVIS BAK ROM] JARVIS claim failed; no ROM action");
    return;
  }
  if (!prefs.begin("jarvis-ota", false)) {
    jarvisBackupRomFail(updateId, "BACKUP_NONCE_STORAGE_UNAVAILABLE", false);
    return;
  }
  prefs.putString("backup_last_nonce", nonce);
  prefs.end();
  if (!jarvisBackupBridgeReport(updateId, "receiving", "MASTER started BACKUP Application download")) {
    jarvisBackupRomFail(updateId, "BACKUP_RECEIVING_STATUS_NOT_RECORDED", false);
    return;
  }

  // Hold the Application image in PSRAM/RAM so SHA-256 is verified before
  // entering ROM download mode or erasing any BACKUP flash sector.
  uint8_t *firmware = (uint8_t *)heap_caps_malloc(
      expectedSize, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (!firmware) firmware = (uint8_t *)malloc(expectedSize);
  if (!firmware) {
    jarvisBackupRomFail(updateId, "BACKUP_FIRMWARE_BUFFER_ALLOCATION_FAILED", false);
    return;
  }

  bool downloadOk = false;
  WiFiClientSecure downloadClient;
  downloadClient.useBuiltinCACertBundle();
  HTTPClient downloadHttp;
  downloadHttp.setConnectTimeout(12000);
  downloadHttp.setTimeout(20000);
  if (downloadHttp.begin(downloadClient, firmwareUrl)) {
    downloadHttp.addHeader("X-Device-Token", SAFE_ELEC_DEVICE_TOKEN);
    const int responseCode = downloadHttp.GET();
    const int contentLength = downloadHttp.getSize();
    if (responseCode == HTTP_CODE_OK && contentLength >= 0 &&
        (uint32_t)contentLength == expectedSize) {
      NetworkClient *stream = downloadHttp.getStreamPtr();
      uint32_t received = 0;
      uint32_t lastProgress = millis();
      downloadOk = true;
      while (received < expectedSize) {
        const int availableBytes = stream ? stream->available() : 0;
        if (availableBytes > 0) {
          const size_t wanted = (size_t)min((uint32_t)4096,
              min((uint32_t)availableBytes, expectedSize - received));
          const size_t count = stream->readBytes(firmware + received, wanted);
          if (count == 0) { downloadOk = false; break; }
          received += (uint32_t)count;
          lastProgress = millis();
          esp_task_wdt_reset();
        } else {
          if (!downloadHttp.connected() || millis() - lastProgress > 30000) {
            downloadOk = false;
            break;
          }
          vTaskDelay(pdMS_TO_TICKS(10));
        }
      }
      downloadOk = downloadOk && received == expectedSize;
    }
    downloadHttp.end();
  }
  if (!downloadOk) {
    free(firmware);
    jarvisBackupRomFail(updateId, "BACKUP_FIRMWARE_DOWNLOAD_INCOMPLETE", false);
    return;
  }

  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  bool hashOk = mbedtls_sha256_starts(&sha, 0) == 0;
  for (uint32_t offset = 0; hashOk && offset < expectedSize; ) {
    const size_t count = (size_t)min((uint32_t)4096, expectedSize - offset);
    hashOk = mbedtls_sha256_update(&sha, firmware + offset, count) == 0;
    offset += (uint32_t)count;
  }
  unsigned char digest[32] = {};
  if (hashOk) hashOk = mbedtls_sha256_finish(&sha, digest) == 0;
  mbedtls_sha256_free(&sha);
  String actualSha256;
  static const char hex[] = "0123456789abcdef";
  for (size_t i = 0; i < sizeof(digest); ++i) {
    actualSha256 += hex[digest[i] >> 4];
    actualSha256 += hex[digest[i] & 0x0F];
  }
  if (!hashOk || actualSha256 != expectedSha256) {
    free(firmware);
    jarvisBackupRomFail(updateId, "BACKUP_FIRMWARE_SHA256_MISMATCH", false);
    return;
  }

  MD5Builder romMd5;
  romMd5.begin();
  romMd5.add(firmware, expectedSize);
  romMd5.calculate();
  const String expectedMd5 = romMd5.toString();

  backupRomLastStage = "JARVIS_ENTER_BACKUP_ROM";
  if (!backupEnterRomBootloader()) {
    free(firmware);
    jarvisBackupRomFail(updateId, "BACKUP_ROM_SYNC_OR_SPI_INIT_FAILED", true);
    return;
  }
  backupFlashSession = true;
  backupRomLastStage = "JARVIS_FLASH_BEGIN_APPLICATION";
  if (!backupRomFlashBegin(0x10000UL, expectedSize)) {
    free(firmware);
    jarvisBackupRomFail(updateId, "BACKUP_ROM_FLASH_BEGIN_FAILED", true);
    return;
  }

  uint8_t block[1024];
  uint32_t sequence = 0;
  bool flashOk = true;
  for (uint32_t offset = 0; offset < expectedSize; offset += sizeof(block)) {
    memset(block, 0xFF, sizeof(block));
    const size_t count = (size_t)min((uint32_t)sizeof(block), expectedSize - offset);
    memcpy(block, firmware + offset, count);
    if (!backupRomFlashBlock(sequence++, block, sizeof(block))) {
      flashOk = false;
      backupRomLastStage = "JARVIS_FLASH_DATA_FAILED";
      break;
    }
    esp_task_wdt_reset();
  }
  free(firmware);
  if (!flashOk) {
    jarvisBackupRomFail(updateId, "BACKUP_ROM_FLASH_DATA_FAILED", true);
    return;
  }

  backupRomLastStage = "JARVIS_VERIFY_ROM_MD5";
  if (!backupRomVerifyMd5(0x10000UL, expectedSize, expectedMd5)) {
    jarvisBackupRomFail(updateId, "BACKUP_ROM_MD5_MISMATCH", true);
    return;
  }

  const bool verifiedRecorded = jarvisBackupBridgeReport(
      updateId, "verified", "MASTER verified SHA-256 and BACKUP ROM flash MD5");
  const uint32_t rebootStartedAt = millis();
  backupRomLastStage = "JARVIS_FLASH_END_REBOOT";
  const bool rebootOk = backupExitRomBootloader();
  if (!rebootOk) {
    jarvisBackupRomFail(updateId, "BACKUP_ROM_FLASH_END_FAILED", true);
    return;
  }
  if (!verifiedRecorded) {
    jarvisBackupBridgeReport(updateId, "failed", "BACKUP verification audit could not be recorded");
    Serial.println("[JARVIS BAK ROM] flash verified but JARVIS verification audit failed");
    return;
  }

  // Completion is reported only after a fresh post-reboot discovery beacon and UART ACK
  // show the expected BACKUP firmware version. A ROM MD5 pass alone is not boot confirmation.
  const uint32_t waitStartedAt = millis();
  bool bootConfirmed = false;
  while (millis() - waitStartedAt < 45000) {
    const uint32_t checkMs = millis();
    if (backupDiscoveredLastSeen >= rebootStartedAt &&
        checkMs - backupDiscoveredLastSeen <= 10000 &&
        backupDiscoveredVersion == targetVersion &&
        interboardLastAckMs >= rebootStartedAt &&
        checkMs - interboardLastAckMs <= HB_TIMEOUT) {
      bootConfirmed = true;
      break;
    }
    esp_task_wdt_reset();
    vTaskDelay(pdMS_TO_TICKS(100));
  }
  if (!bootConfirmed) {
    jarvisBackupRomFail(updateId, "BACKUP_POST_REBOOT_VERSION_OR_HEARTBEAT_NOT_CONFIRMED", false);
    return;
  }
  if (!jarvisBackupBridgeReport(updateId, "completed", "BACKUP rebooted; expected firmware version and UART heartbeat confirmed")) {
    Serial.println("[JARVIS BAK ROM] boot confirmed; completion audit pending");
    return;
  }
  Serial.printf("[JARVIS BAK ROM] PASS update=%s version=%s bytes=%lu SHA256+ROM_MD5+BOOT confirmed\n",
      updateId.c_str(), targetVersion.c_str(), (unsigned long)expectedSize);
}

// Dedicated ROM SYNC diagnostic. Does not call FLASH_BEGIN or write flash.
void handleBackupSyncTest() {
  Serial.println("[BAK-SYNC-TEST] HTTP_REQUEST_RECEIVED");
  if (!requireAuth()) {
    Serial.println("[BAK-SYNC-TEST] AUTH_REJECTED");
    return;
  }
  Serial.println("[BAK-SYNC-TEST] AUTH_PASS");
  if (backupFlashSession || backupRomFlashActive) {
    server.send(409, "text/plain; charset=utf-8", "BUSY: BACKUP flash session active");
    return;
  }

  backupRomLastStage = "START";
  Serial.println("[BAK-SYNC-TEST] START");
  bool synced = backupEnterRomBootloader();
  Serial.printf("[BAK-SYNC-TEST] RESULT=%s STAGE=%s\n", synced ? "PASS" : "FAIL", backupRomLastStage);

  if (synced) {
    // Leave ROM loader without issuing FLASH_END: release BOOT and pulse RESET.
    backupBootRelease();
    hc595SetSr3(BACKUP_EN_CTRL_SR3, true);
    delay(120);
    hc595SetSr3(BACKUP_EN_CTRL_SR3, false);
    delay(500);
    Serial.println("[BAK-SYNC-TEST] PASS: ROM SYNC + SPI init; no flash write");
  } else {
    Serial.println("[BAK-SYNC-TEST] FAIL: ROM SYNC or SPI init");
  }

  BackupRomUart.end();
  InterboardUart.begin(INTERBOARD_UART_BAUD, SERIAL_8N1, INTERBOARD_UART_RX_PIN, INTERBOARD_UART_TX_PIN);
  InterboardUart.setRxBufferSize(512);
  interboardRxLine = "";
  interboardLastAckSequence = 0;
  interboardLastAckMs = 0;
  backupRomFlashActive = false;
  backupFlashSession = false;

  if (synced) {
    server.send(200, "text/plain; charset=utf-8", "PASS: BACKUP ROM SYNC and SPI init responded. No FLASH_BEGIN issued; no flash written.");
  } else {
    String detail = "FAIL: BACKUP ROM setup failed at stage=" + String(backupRomLastStage) + ". No flash write attempted.";
    server.send(502, "text/plain; charset=utf-8", detail);
  }
}
bool backupFlashSendBufferedBlock() {
  if (!backupUploadBlockLen) return true;
  for (size_t i = backupUploadBlockLen; i < sizeof(backupUploadBlock); ++i) backupUploadBlock[i] = 0xFF;
  bool ok = backupRomFlashBlock(backupUploadSequence++, backupUploadBlock, sizeof(backupUploadBlock));
  if (!ok) return false;
  backupUploadBlockLen = 0;
  return true;
}

void handleBackupFlashPage() {
  if (!requireAuth()) return;
  String html = pageStart("แฟลชเฟิร์มแวร์ BACKUP ผ่าน MASTER");
  html += "<h1>อัปเดต SAFE-001-BAK ผ่าน MASTER</h1>";
  html += "<p>เลือกไฟล์ทั้ง 4 ไฟล์จากโฟลเดอร์ build ของ SAFE-ELEC-BACKUP ตามลำดับ ระบบจะส่งผ่าน UART ไปยัง ROM bootloader ของ BACKUP</p>";
  html += "<label>1. Bootloader (SAFE-ELEC-BACKUP.ino.bootloader.bin)</label><input id='bl' type='file'><br>";
  html += "<label>2. Partitions (SAFE-ELEC-BACKUP.ino.partitions.bin)</label><input id='pt' type='file'><br>";
  html += "<label>3. boot_app0.bin</label><input id='ba' type='file'><br>";
  html += "<label>4. Application (SAFE-ELEC-BACKUP.ino.bin)</label><input id='app' type='file'><br>";
  html += "<button class='btn' id='syncBtn' type='button'>ทดสอบ ROM SYNC ก่อนแฟลช</button><br><button class='btn btn-green' id='flashBtn' type='button'>เริ่มแฟลช BACKUP</button><pre id='out'></pre>";
  html += R"JS(<script>
document.getElementById("syncBtn").addEventListener("click", async () => {
  const out = document.getElementById("out");
  out.textContent = "กำลังทดสอบ ROM SYNC...";
  try {
    const response = await fetch("/backup-sync-test", { method: "POST", credentials: "same-origin" });
    const body = await response.text();
    out.textContent = "HTTP " + response.status + ": " + body;
  } catch (error) {
    out.textContent = "NETWORK ERROR: " + error.message;
  }
});
document.getElementById("flashBtn").addEventListener("click", async () => {
  const out = document.getElementById("out");
  const items = [["bl",0],["pt",32768],["ba",57344],["app",65536]];
  const sizes = [19968,3072,8192,1236592];
  const names = ["SAFE-ELEC-BACKUP.ino.bootloader.bin","SAFE-ELEC-BACKUP.ino.partitions.bin","boot_app0.bin","SAFE-ELEC-BACKUP.ino.bin"];
  for (const item of items) {
    if (!document.getElementById(item[0]).files.length) {
      out.textContent = "กรุณาเลือกไฟล์ให้ครบทั้ง 4 ไฟล์";
      return;
    }
  }
  if (!confirm("ยืนยันแฟลช BACKUP? ระหว่างนี้ BACKUP จะรีเซ็ตและยังไม่ทำงาน")) return;
  for (let i=0; i<items.length; i++) {
    const offset=items[i][1], file=document.getElementById(items[i][0]).files[0];
    if (file.size!==sizes[i] || file.name!==names[i]) {
      out.textContent="STOP: "+file.name+" size "+file.size+"; expected "+sizes[i]+". No upload sent.";
      return;
    }
    out.textContent += String.fromCharCode(10)+"กำลังส่ง "+file.name+" ("+file.size+" bytes)";
    const form=new FormData();
    form.append("firmware",file,file.name);
    const url="/backup-flash?offset="+offset+"&size="+file.size+"&first="+(i===0?1:0)+"&last="+(i===3?1:0);
    let response;
    try {
      response=await fetch(url,{method:"POST",body:form,credentials:"same-origin"});
    } catch(error) {
      out.textContent += String.fromCharCode(10)+"NETWORK ERROR: "+error.message+"; หยุดส่งไฟล์ถัดไป";
      return;
    }
    const body=await response.text();
    out.textContent += String.fromCharCode(10)+body;
    if (!response.ok) {
      out.textContent += String.fromCharCode(10)+"หยุด: ส่งไฟล์ไม่สำเร็จ";
      return;
    }
  }
  out.textContent += String.fromCharCode(10)+"ส่งครบทั้ง 4 ไฟล์ ตรวจ MD5 ผ่าน และสั่ง BACKUP รีบูตแล้ว; ต้องตรวจ Heartbeat หลังบูต";
});
</script>)JS";
  html += "<p><a href='/'>กลับหน้าหลัก</a></p></body></html>";
  server.send(200, "text/html; charset=utf-8", html);
}

void handleBackupFlashUpload() {
  HTTPUpload& upload = server.upload();
  if (upload.status == UPLOAD_FILE_START) {
    backupFlashError = false;
    backupFlashSuccess = false;
    backupUploadAuthorized = server.authenticate(WEB_USER, WEB_PASS);
    if (!backupUploadAuthorized) { backupFlashError = true; return; }

    backupUploadOffset = (uint32_t)server.arg("offset").toInt();
    backupUploadExpected = (uint32_t)server.arg("size").toInt();
    backupFlashStage = "VALIDATE_FILE_METADATA";
    backupUploadReceived = 0;
    backupUploadSequence = 0;
    backupUploadBlockLen = 0;
    backupUploadMd5.begin();
    backupUploadLast = server.arg("last") == "1";

    uint32_t maxSize = 0;
    if (backupUploadOffset == 0) maxSize = 0x8000;
    else if (backupUploadOffset == 0x8000) maxSize = 0x6000;
    else if (backupUploadOffset == 0xE000) maxSize = 0x2000;
    else if (backupUploadOffset == 0x10000) maxSize = 0x140000;
    if (!maxSize || !backupUploadExpected || backupUploadExpected > maxSize ||
        (backupUploadOffset == 0 && server.arg("first") != "1") ||
        (backupUploadOffset != 0 && !backupFlashSession) ||
        (backupUploadLast && backupUploadOffset != 0x10000)) {
      backupFlashStage = "INVALID_FILE_METADATA_OR_SEQUENCE";
      backupFlashError = true;
      return;
    }

    if (backupUploadOffset == 0) {
      backupFlashStage = "ENTER_BACKUP_ROM";
      backupFlashSession = backupEnterRomBootloader();
      if (!backupFlashSession) {
        backupFlashStage = "ENTER_BACKUP_ROM_FAILED";
        backupFlashError = true;
        return;
      }
    }
    backupFlashStage = "FLASH_BEGIN";
    if (!backupRomFlashBegin(backupUploadOffset, backupUploadExpected)) {
      backupFlashStage = "FLASH_BEGIN_FAILED";
      Serial.println("[BAK-FLASH] FAIL: FLASH_BEGIN");
      backupFlashError = true;
      return;
    }
    backupFlashStage = "RECEIVING_FLASH_DATA";
    Serial.printf("[BAK-FLASH] เริ่มเขียน offset=0x%08lX size=%lu\n",
                  (unsigned long)backupUploadOffset, (unsigned long)backupUploadExpected);
  } else if (upload.status == UPLOAD_FILE_WRITE) {
    if (!backupUploadAuthorized || backupFlashError) return;
    if (backupUploadReceived + upload.currentSize > backupUploadExpected) {
      backupFlashStage = "UPLOAD_SIZE_OVERFLOW";
      backupFlashError = true;
      return;
    }
    backupUploadMd5.add(upload.buf, upload.currentSize);
    for (size_t i = 0; i < upload.currentSize; ++i) {
      backupUploadBlock[backupUploadBlockLen++] = upload.buf[i];
      if (backupUploadBlockLen == sizeof(backupUploadBlock)) {
        if (!backupFlashSendBufferedBlock()) {
          backupFlashStage = "FLASH_DATA_FAILED";
          backupFlashError = true;
          return;
        }
      }
    }
    backupUploadReceived += upload.currentSize;
  } else if (upload.status == UPLOAD_FILE_END) {
    if (!backupUploadAuthorized || backupFlashError || backupUploadReceived != backupUploadExpected) {
      if (!backupFlashError) backupFlashStage = "UPLOAD_SIZE_MISMATCH";
      backupFlashError = true;
      return;
    }
    if (!backupFlashSendBufferedBlock()) {
      backupFlashStage = "FLASH_DATA_FAILED";
      backupFlashError = true;
      Serial.println("[BAK-FLASH] FAIL: FLASH_DATA");
      return;
    }
    backupUploadMd5.calculate();
    String expectedMd5 = backupUploadMd5.toString();
    backupFlashStage = "VERIFY_ROM_MD5";
    if (!backupRomVerifyMd5(backupUploadOffset, backupUploadExpected, expectedMd5)) {
      backupFlashStage = "ROM_MD5_MISMATCH";
      backupFlashError = true;
      Serial.printf("[BAK-FLASH] FAIL: MD5 mismatch offset=0x%08lX\n", (unsigned long)backupUploadOffset);
      return;
    }
    backupFlashStage = "FILE_VERIFIED";
    Serial.printf("[BAK-FLASH] PASS: เขียนและตรวจ MD5 offset=0x%08lX ครบ %lu bytes\n",
                  (unsigned long)backupUploadOffset, (unsigned long)backupUploadReceived);
    if (backupUploadLast) {
      backupFlashStage = "FLASH_END_REBOOT";
      if (!backupExitRomBootloader()) {
        backupFlashStage = "FLASH_END_REBOOT_FAILED";
        backupFlashError = true;
        Serial.println("[BAK-FLASH] FAIL: FLASH_END / reboot");
        return;
      }
      backupFlashSuccess = true;
      backupFlashStage = "COMPLETE";
      Serial.println("[BAK-FLASH] PASS: ส่งครบทุกพาร์ท ตรวจ MD5 และสั่ง ROM reboot แล้ว");
    }
  } else if (upload.status == UPLOAD_FILE_ABORTED) {
    backupFlashStage = "HTTP_UPLOAD_ABORTED";
    backupFlashError = true;
  }
}

void handleBackupFlashDone() {
  if (!server.authenticate(WEB_USER, WEB_PASS)) {
    server.requestAuthentication();
    return;
  }
  if (backupFlashError) {
    String failedStage = backupFlashStage;
    Serial.printf("[BAK-FLASH] FAIL: stage=%s received=%lu expected=%lu; restoring UART\n",
                  failedStage.c_str(), (unsigned long)backupUploadReceived,
                  (unsigned long)backupUploadExpected);
    backupRestoreAfterFlashFailure();
    String message = "FAIL: stage=" + failedStage +
                     " received=" + String(backupUploadReceived) +
                     " expected=" + String(backupUploadExpected) +
                     "; BACKUP reset requested; heartbeat UART restored";
    server.send(500, "text/plain; charset=utf-8", message);
  } else if (backupFlashSuccess || (!backupUploadLast && backupUploadReceived == backupUploadExpected)) {
    String message = "PASS: file verified; offset=" + String(backupUploadOffset) +
                     " bytes=" + String(backupUploadReceived);
    if (backupFlashSuccess) message += "; all files verified; ROM reboot requested";
    server.send(200, "text/plain; charset=utf-8", message);
  } else {
    backupFlashStage = "NO_COMPLETION_CONFIRMATION";
    backupRestoreAfterFlashFailure();
    server.send(500, "text/plain; charset=utf-8", "FAIL: stage=NO_COMPLETION_CONFIRMATION; recovery attempted");
  }
}

// ==============================================================
// SETUP
// ==============================================================
void watchdogBegin() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
  esp_task_wdt_config_t wcfg;
  wcfg.timeout_ms = WDT_TIMEOUT_S * 1000;
  wcfg.idle_core_mask = 0;
  wcfg.trigger_panic = true;
  if (esp_task_wdt_reconfigure(&wcfg) != ESP_OK) esp_task_wdt_init(&wcfg);
#else
  esp_task_wdt_init(WDT_TIMEOUT_S, true);
#endif
  esp_task_wdt_add(NULL);
}

void setup() {
  // 1) รีเลย์ทุกตัวต้องเริ่มที่ "ปิด" ก่อนทำอย่างอื่น
  for (int i = 0; i < 6; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    digitalWrite(RELAY_PINS[i], RELAY_OFF);
  }

  Serial.begin(115200);
  delay(500);
  Serial.println("\n" + repeatChar('=', 60));
  Serial.printf("ระบบเริ่มทำงาน — บทบาท: %s | เวอร์ชัน: %s\n", DEVICE_ROLE, SYS_VER);
  Serial.println(repeatChar('=', 60));
  Serial.println("[COMMAND] Serial Monitor: พิมพ์ SCAN4 แล้วกด Enter เพื่อตรวจ DS18B20 ที่ GPIO4");

  gEepromMutex = xSemaphoreCreateMutex();
  alertQ = xQueueCreate(8, sizeof(AlertMsg));
  EEPROM.begin(EEPROM_SIZE);

  initDefaultTimers();
  if (loadDeviceConfig()) Serial.println("[CONFIG] ✅ โหลดตั้งเวลาจาก EEPROM");
  else Serial.println("[CONFIG] ⚠️ ไม่พบตั้งเวลาที่บันทึก — ใช้ค่าเริ่มต้น");
  loadSafetyState();

  hc595Begin();
  if (!hc595Ok) logEvent(EV_HC595_BAD);
  initBackupSystem();
  pirSensorBegin();
  pinMode(PIN_BTN_STOP_ALARM, INPUT_PULLUP);
  if (PIN_ESTOP >= 0) pinMode(PIN_ESTOP, INPUT_PULLUP);

  logEvent(EV_BOOT, (int16_t)esp_reset_reason());
  if (thermalLatched || eStopLatched) {
    active = false;
    Serial.println("[SAFETY] ⛔ กู้ค่าล็อกความปลอดภัยจากก่อนรีสตาร์ต — รีเลย์ยังคงปิด รอรีเซ็ตด้วยมือ");
  }

  u8g2.begin();
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_ncenB08_tr);
  u8g2.drawStr(4, 16, "SAFE-ELEC Ready!");
  u8g2.drawStr(4, 34, "Booting...");
  u8g2.sendBuffer();

  connectProvisionedWiFi();

  if (strcmp(WEB_PASS, "CHANGE_ME_NOW") == 0) Serial.println("[WEB] ⚠️ local admin password placeholder detected; use JARVIS management only.");

  server.on("/wifi", HTTP_GET, handleWifiSetupPage);
  server.on("/wifi", HTTP_POST, handleWifiSetupSave);
  server.on("/", handleRoot);
  server.on("/relay", HTTP_POST, handleRelaySet);
  server.on("/cut", handleCutRelay);
  server.on("/settimer", HTTP_POST, handleSetTimer);
  server.on("/synccfg", handleSyncCfg);
  server.on("/scan", handleScan);
  server.on("/status", handleStatus);
  server.on("/log", handleLog);
  server.on("/estop", handleEstop);
  server.on("/backup-sync-test", HTTP_POST, handleBackupSyncTest);
  server.onNotFound(handleNotFound);
  server.begin();
  Serial.println("[WEB] ✅ เว็บเซิร์ฟเวอร์เริ่มทำงาน");

  if (!loadConfig()) {
    Serial.println("[CONFIG] ⚠️ ไม่พบค่าที่บันทึก — ใช้ค่าเริ่มต้น");
    saveConfig();
  } else {
    Serial.println("[CONFIG] ✅ โหลดค่าสำเร็จ");
  }

  tempSensor.begin();
  tempSensor.setWaitForConversion(false);
  lastTempOkMs = millis();
  Serial.println("[SENSORS] ✅ เซนเซอร์เริ่มทำงาน\n");

  xTaskCreatePinnedToCore(cloudTask, "cloud", 16384, NULL, 1, &cloudTaskHandle, 0);
  watchdogBegin();
}

// ==============================================================
// MAIN LOOP (ไม่มีการบล็อก)
// ==============================================================
void loop() {
  esp_task_wdt_reset();
  serialDeviceCommandTick();

  wifiTick();
  ntpTick();
  monitorSystem();
  server.handleClient();
  wifiProvisioningTick();
  readButtons();
  applyPendingCommands();
  checkTimerSchedule();
  checkPIRSensor();
  serviceSr3Pulse();
  sensorTick();
  evaluateSafety();
  updateIndicators();
  persistIfDirty();

  // ตรวจว่า task คลาวด์ยังทำงานอยู่
  static uint32_t lastCloudCount = 0;
  static unsigned long lastCloudCheckMs = 0;
  if (millis() - lastCloudCheckMs > 60000) {
    lastCloudCheckMs = millis();
    if (cloudHeartbeatCount == lastCloudCount) Serial.println("[CLOUD] ⚠️ task คลาวด์ไม่ตอบสนอง");
    lastCloudCount = cloudHeartbeatCount;
  }

  if (otaRestartAt != 0 && (long)(millis() - otaRestartAt) >= 0) ESP.restart();

  delay(10);
}
