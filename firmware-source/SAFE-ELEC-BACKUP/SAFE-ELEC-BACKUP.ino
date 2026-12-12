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
#include <ArduinoJson.h>   // ต้องใช้ v6.x
#include <EEPROM.h>
#include <cmath>
#include <time.h>
#include "esp_task_wdt.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "freertos/queue.h"
#include "secrets.h"
#ifndef SAFE_ELEC_SETUP_AP_PASSWORD
#define SAFE_ELEC_SETUP_AP_PASSWORD ""
#endif

// ==============================================================
// ตัวเลือกนโยบาย (ยังรอการยืนยันจากเจ้าของระบบ — ค่าตั้งต้นคือพฤติกรรมเดิม/ปลอดภัยไว้ก่อน)
// ==============================================================
#ifndef IS_MAIN_DEVICE
#define IS_MAIN_DEVICE                  false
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
// Dedicated inter-board UART2 pins on both boards.
// MASTER GPIO17 (TX) -> BACKUP GPIO18 (RX); MASTER GPIO18 (RX) <- BACKUP GPIO17 (TX); GND shared.
#define INTERBOARD_UART_TX_PIN 17
#define INTERBOARD_UART_RX_PIN 18
#define INTERBOARD_UART_BAUD   115200
#ifndef SAFE_ELEC_DEVICE_TOKEN
#define SAFE_ELEC_DEVICE_TOKEN ""
#endif

// JARVIS signed firmware authorization and verified OTA pipeline.
#include "JarvisFirmwareAuth.h"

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
bool interboardWifiConnectPending=false;
bool interboardWifiCloudAckPending=false;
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
  // Match MASTER: keep the device-scoped setup password loaded from NVS
  // when a direct/source build has no JARVIS-injected compile-time secret.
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


// SAFE-ELEC local discovery beacon: BACKUP announces its DHCP IP/version; MASTER listens.
static const uint16_t SAFE_ELEC_DISCOVERY_PORT = 42117;
WiFiUDP safeElecDiscoveryUdp;
bool safeElecDiscoveryUdpStarted = false;
unsigned long safeElecLastDiscoveryBeacon = 0;

const int RELAY_PINS[6] = { PIN_RELAY_Z1, PIN_RELAY_Z2, PIN_RELAY_Z3, PIN_RELAY_Z4, PIN_RELAY_Z5, PIN_RELAY_Z6 };

SemaphoreHandle_t gEepromMutex = NULL;
QueueHandle_t     alertQ = NULL;
portMUX_TYPE      cfgMux = portMUX_INITIALIZER_UNLOCKED;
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

float tC = NAN, hR = NAN;
float lastGoodT = NAN, lastGoodH = NAN;
float dsT = NAN;
unsigned long lastTempOkMs = 0, lastHumiOkMs = 0;
bool sensorsOk = false, sensorFault = false;

bool alarmSent = false;          // แจ้งเตือน 65°C ส่งแล้ว
bool tempAlertActive = false;
bool humiAlert = false;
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
bool relayZone[6] = {false, false, false, false, false, false};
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
portMUX_TYPE commandMux = portMUX_INITIALIZER_UNLOCKED;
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
          (pin >= 4 && pin <= 16) ||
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
  else if (humiAlert)      errCode = "ความชื้นสูง";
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
  // SAFE-ELEC uses local cabinet buzzer + Dashboard only. No external LINE/SMS/email.
  Serial.println(String(urgent ? "[LOCAL ALERT] " : "[LOCAL INFO] ") + msg);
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
  Serial.printf("[LINK] UART2 ready: TX=GPIO%d RX=GPIO%d baud=%lu\n", INTERBOARD_UART_TX_PIN, INTERBOARD_UART_RX_PIN, (unsigned long)INTERBOARD_UART_BAUD);
}

void sendHeartbeat() {
  if (!IS_MAIN_DEVICE || !failoverEnabled()) return;

  // รับ ACK แบบไม่บล็อก และยอมรับเฉพาะ sequence ที่ส่งล่าสุด
  while (InterboardUart.available()) {
    char c = (char)InterboardUart.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (interboardRxLine.startsWith("ACK:")) {
        uint32_t ackSequence = (uint32_t)interboardRxLine.substring(4).toInt();
        if (ackSequence == interboardTxSequence && ackSequence != 0) {
          interboardLastAckSequence = ackSequence;
          interboardLastAckMs = millis();
          systemState.lastHB = interboardLastAckMs;
        }
      }
      interboardRxLine = "";
    } else if (interboardRxLine.length() < 40) {
      interboardRxLine += c;
    } else {
      interboardRxLine = "";
    }
  }

  unsigned long now = millis();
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

void sendFactoryDataToMaster() {
  DeviceConfig snapshot;
  portENTER_CRITICAL(&cfgMux);
  memcpy(&snapshot, &configData, sizeof(DeviceConfig));
  portEXIT_CRITICAL(&cfgMux);

  StaticJsonDocument<1024> doc;
  doc["name"] = snapshot.deviceName;
  doc["type"] = snapshot.customerType;
  doc["autoBackup"] = snapshot.autoBackupEnabled;
  doc["brightness"] = snapshot.brightnessThreshold;
  JsonArray timers = doc.createNestedArray("timers");
  for (int i = 0; i < 6; ++i) {
    JsonObject item = timers.createNestedObject();
    item["enabled"] = snapshot.timer[i].enabled;
    item["hourOn"] = snapshot.timer[i].hourOn;
    item["minuteOn"] = snapshot.timer[i].minuteOn;
    item["hourOff"] = snapshot.timer[i].hourOff;
    item["minuteOff"] = snapshot.timer[i].minuteOff;
    JsonArray days = item.createNestedArray("days");
    for (int d = 0; d < 7; ++d) days.add(snapshot.timer[i].activeDays[d]);
  }
  InterboardUart.print("FACTORY:");
  serializeJson(doc, InterboardUart);
  InterboardUart.print('\n');
  Serial.println("[BACKUP FACTORY TX] factory config sent to MASTER");
}

void checkHeartbeat() {
  if (IS_MAIN_DEVICE || !failoverEnabled()) return;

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
      } else if (interboardRxLine.startsWith("WIFI:")) {
        StaticJsonDocument<384> wifiDoc;
        DeserializationError wifiError = deserializeJson(wifiDoc, interboardRxLine.substring(5));
        const char* receivedSsid = wifiDoc["ssid"] | "";
        const char* receivedPass = wifiDoc["pass"] | "";
        String incomingSsid(receivedSsid);
        String incomingPass(receivedPass);
        incomingSsid.trim();
        const bool validCredentials = !wifiError &&
          incomingSsid.length() > 0 && incomingSsid.length() <= 32 &&
          incomingPass.length() <= 63 &&
          (incomingPass.length() == 0 || incomingPass.length() >= 8);
        const bool credentialsUnchanged = wifiCredentialsLoaded &&
          wifiSsidRuntime == incomingSsid && wifiPassRuntime == incomingPass;
        const bool credentialsPersisted = credentialsUnchanged ||
          (validCredentials && saveWifiCredentialsToNvs(incomingSsid, incomingPass) &&
           loadWifiCredentials() && wifiSsidRuntime == incomingSsid &&
           wifiPassRuntime == incomingPass);
        if (validCredentials && credentialsPersisted) {
          const bool routerAlreadyConnected = WiFi.status() == WL_CONNECTED &&
            WiFi.localIP() != IPAddress(0, 0, 0, 0);
          if (credentialsUnchanged && routerAlreadyConnected && cloudOnline &&
              !interboardWifiCloudAckPending) {
            // Re-send the final ACK if the previous UART ACK was lost.
            InterboardUart.print("WIFI:ACK\n");
          } else {
            if (!credentialsUnchanged || !interboardWifiCloudAckPending) {
              interboardWifiCloudAckPending = true;
              cloudOnline = false;
              cloudRetryAt = 0;
            }
            if (!credentialsUnchanged || !routerAlreadyConnected) {
              interboardWifiConnectPending = true;
            }
          }
          Serial.println("[WiFi-LINK] MASTER credentials verified in BACKUP NVS; waiting for router and Mini Server (values hidden)");
        } else {
          InterboardUart.print("WIFI:NACK\n");
          Serial.println("[WiFi-LINK] MASTER credentials rejected or NVS verification failed");
        }
      } else if (interboardRxLine == "FACTORY:GET") {
        sendFactoryDataToMaster();
      }
      interboardRxLine = "";
    } else if (interboardRxLine.length() < 1200) {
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
  if (isnan(hR)) strlcpy(c, "--", sizeof(c)); else snprintf(c, sizeof(c), "%.0f", hR);
  if (isnan(gndResistance)) strlcpy(e, "--", sizeof(e)); else snprintf(e, sizeof(e), "%.1f", gndResistance);
  char l3[40]; snprintf(l3, sizeof(l3), "T:%sC H:%s%% Rg:%s", a, c, e);
  u8g2.drawStr(0, 28, l3);

  char l4[40]; snprintf(l4, sizeof(l4), "PIR:%s %s %s", pirDetected ? "Y" : "N", IS_MAIN_DEVICE ? "MAIN" : "BKUP", systemState.iAmInControl ? "CTRL" : "STBY");
  u8g2.drawStr(0, 38, l4);

  const char* st = eStopLatched ? "E-STOP" : (thermalLatched ? "CUT-TEMP" : (sensorFault ? "SENSOR" : (tempAlertActive ? "TEMP-HI" : (humiAlert ? "HUMI-HI" : "NORMAL"))));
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

  hR = NAN;

  tempSensor.requestTemperatures();
  dsReqAt = now;
  dsPending = true;
  recomputeTemp();

  readLDR();
  readElectricalSensors();
  checkElectricalLimits();

  sensorsOk = !isnan(tC);
  Serial.printf("[SENSORS] อุณหภูมิ: %.1f°C | ความชื้น: %.0f%% | คน: %s | I: %.1f/%.1f/%.1f A | V: %.0f\n",
                tC, hR, pirDetected ? "พบ" : "ไม่พบ", currentL1, currentL2, currentL3, voltageLN);
  updateDisplay();
}

// ==============================================================
// ความปลอดภัย: อุณหภูมิ 50/65/80 + ความชื้น 75% + เซนเซอร์ขัดข้อง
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
  if (!isnan(hR)) {
    if (hR >= HUMI_HIGH_LIMIT && !humiAlert) {
      humiAlert = true;
      logEvent(EV_HUMI_HIGH, (int16_t)hR);
      lineNotify("⚠️ ความชื้นสูง " + String(hR, 0) + "%", false);
    } else if (humiAlert && hR < HUMI_HIGH_LIMIT - 5.0f) {
      humiAlert = false;
    }
  }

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
  hc595SetSr2(SR2_Q0, fanWanted || humiAlert || thermalLatched);
  updateErrCode();
}

void updateIndicators() {
  bool alarmCond = thermalLatched || eStopLatched || sensorFault;
  bool alertLed = alarmCond || tempAlertActive || humiAlert || elecAlert;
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
  // Manual control only: scheduled switching is disabled for Z1-Z6.
  for (int i = 0; i < 6; i++) {
    configData.timer[i].enabled = false;
    configData.timer[i].hourOn = 0;
    configData.timer[i].minuteOn = 0;
    configData.timer[i].hourOff = 0;
    configData.timer[i].minuteOff = 0;
    for (int d = 0; d < 7; d++) configData.timer[i].activeDays[d] = false;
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
  // Keep the existing MASTER/BACKUP failover shutdown safeguard.
  if (!systemState.iAmInControl) {
    for (int i = 0; i < 6; i++) {
      if (relayZone[i]) setRelayZoneSrc(i, false, SRC_FAILOVER);
    }
    return;
  }

  // Time-based relay control is disabled for Z1-Z6.
  // Relays change only from manual commands or existing safety/failover logic.
}

// ==============================================================
// Wi-Fi (เชื่อมต่อกลับอัตโนมัติ ไม่บล็อก)
// ==============================================================
void wifiTick() {
  // The provisioning state machine owns the first 45-second connection attempt.
  // Do not restart WiFi.begin() while that attempt is still in progress.
  if (wifiSetupConnectPending) return;

  static bool wasUp = false;
  static unsigned long lastTry = 0;
  const unsigned long now = millis();
  if (interboardWifiConnectPending && wifiCredentialsLoaded) {
    interboardWifiConnectPending = false;
    WiFi.disconnect(false, false);
    WiFi.mode(provisioningApActive ? WIFI_AP_STA : WIFI_STA);
    WiFi.begin(wifiSsidRuntime.c_str(), wifiPassRuntime.c_str());
    lastTry = now;
    Serial.println("[WiFi-LINK] Starting BACKUP router connection using saved MASTER credentials");
  }
  const wl_status_t status = WiFi.status();
  const bool hasDhcpAddress = WiFi.localIP() != IPAddress(0, 0, 0, 0);
  const bool up = status == WL_CONNECTED && hasDhcpAddress;

  // Final ACK is sent only after BACKUP has DHCP connectivity and a successful
  // Mini Server request has set cloudOnline=true.
  if (up && cloudOnline && interboardWifiCloudAckPending) {
    InterboardUart.print("WIFI:ACK\n");
    interboardWifiCloudAckPending = false;
    Serial.printf("[WiFi-LINK] BACKUP router+Mini Server verified; DHCP IP=%s; final ACK sent to MASTER\n",
                  WiFi.localIP().toString().c_str());
  }

  if (up && !wasUp) {
    wasUp = true;
    logEvent(EV_WIFI_UP);
    if (provisioningApActive) {
      WiFi.softAPdisconnect(true);
      provisioningApActive = false;
      WiFi.mode(WIFI_STA);
      Serial.println("[WiFi-SETUP] Setup AP stopped after site connection");
    }
  } else if (!up && wasUp) {
    wasUp = false;
    logEvent(EV_WIFI_DOWN);
    Serial.printf("[WiFi] Link lost: status=%d; waiting for independent reconnect\n", (int)status);
  }

  if (!wifiCredentialsLoaded) {
    if (!provisioningApActive) startWifiProvisioningAP();
    return;
  }

  // Retry on disconnected, failed, or connected-without-DHCP states.
  // BACKUP networking remains local and does not depend on MASTER availability.
  if (!up && (lastTry == 0 || now - lastTry >= 15000UL)) {
    lastTry = now;
    Serial.printf("[WiFi] Retry with device-local credentials; status=%d\n", (int)status);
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
// SAFE-ELEC local discovery beacon (BACKUP -> MASTER over existing Wi-Fi LAN)
// Inter-board heartbeat uses UART2 on GPIO17 (TX) / GPIO18 (RX).
// ==============================================================
void backupDiscoveryTick() {
  if (IS_MAIN_DEVICE) return;
  if (WiFi.status() != WL_CONNECTED || WiFi.localIP() == IPAddress(0, 0, 0, 0)) {
    if (safeElecDiscoveryUdpStarted) { safeElecDiscoveryUdp.stop(); safeElecDiscoveryUdpStarted = false; }
    return;
  }
  if (!safeElecDiscoveryUdpStarted) {
    safeElecDiscoveryUdpStarted = (safeElecDiscoveryUdp.begin(SAFE_ELEC_DISCOVERY_PORT) == 1);
    if (safeElecDiscoveryUdpStarted) Serial.printf("[DISCOVERY] BACKUP beacon ready on UDP/%u\n", SAFE_ELEC_DISCOVERY_PORT);
  }
  if (!safeElecDiscoveryUdpStarted || millis() - safeElecLastDiscoveryBeacon < 3000) return;
  safeElecLastDiscoveryBeacon = millis();
  StaticJsonDocument<256> doc;
  doc["magic"] = "SAFE_ELEC_DISCOVERY_V1";
  doc["device_id"] = DEVICE_ID;
  doc["device_role"] = DEVICE_ROLE;
  doc["firmware_version"] = SYS_VER;
  doc["ip_address"] = WiFi.localIP().toString();
  doc["mac_address"] = WiFi.macAddress();
  char packet[256];
  size_t length = serializeJson(doc, packet, sizeof(packet));
  if (length == 0) return;
  safeElecDiscoveryUdp.beginPacket(IPAddress(255, 255, 255, 255), SAFE_ELEC_DISCOVERY_PORT);
  safeElecDiscoveryUdp.write((const uint8_t*)packet, length);
  safeElecDiscoveryUdp.endPacket();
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
  // ทั้ง MASTER และ BACKUP ต้องรายงานตัวตนของตนเองขึ้น Cloud แม้ BACKUP ยังเฝ้าระวังอยู่
  if (WiFi.status() != WL_CONNECTED || !cloudReady()) return;
  const bool forceRelayReport = relayTelemetryForce;
  if (!forceRelayReport && millis() - lastSend < 10000) return;
  if (forceRelayReport) relayTelemetryForce = false;
  lastSend = millis();

  // ⚠️ คงรูปแบบ payload เดิม: เมื่ออ่านไม่ได้ส่งค่าล่าสุดที่ดี ถ้ายังไม่เคยมีใช้ค่าตั้งต้นเดิม (25/60/0)
  // ค่านี้ใช้เฉพาะการส่งออก ตรรกะความปลอดภัยใช้ค่าจริง (NaN) เสมอ
  float sendT = !isnan(tC) ? tC : (!isnan(lastGoodT) ? lastGoodT : 25.0f);
  float sendH = !isnan(hR) ? hR : (!isnan(lastGoodH) ? lastGoodH : 60.0f);

  StaticJsonDocument<1280> doc;
  doc["device_id"] = DEVICE_ID;
  doc["device_role"] = DEVICE_ROLE;
  doc["firmware_version"] = SYS_VER;
  doc["ip_address"] = WiFi.localIP().toString();
  doc["connection_type"] = "wifi_sta";
  doc["in_control"] = systemState.iAmInControl;
  doc["main_online"] = systemState.mainOnline;
  doc["backup_online"] = systemState.backupOnline;
  doc["current_temp"] = sendT;
  doc["current_humidity"] = sendH;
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
    doc["z_gpio_level_" + String(i + 1)] =
        (digitalRead(RELAY_PINS[i]) == HIGH) ? "HIGH" : "LOW";
  }
  doc["cut_signpost"] = hc595GetSr2(SR2_CUT_SIGNPOST);
  doc["cut_awning_light"] = hc595GetSr2(SR2_CUT_AWNING);
  doc["cut_parking_light"] = hc595GetSr2(SR2_CUT_PARKING);
  doc["pir_detected"] = pirDetected;
#if SEND_EXTRA_FIELDS
  doc["sensor_ok"] = sensorsOk;
  doc["err_code"] = errCode;
  doc["safety_latched"] = safetyLockout();
#endif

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
    cloudResult(code >= 200 && code < 300, "status");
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
  html += "<div class='status-line'>ระบบที่กำลังทำงาน: <span class='ok'>" + String(systemState.iAmInControl ? DEVICE_ROLE : (IS_MAIN_DEVICE ? "BACKUP" : "MASTER")) + "</span></div>";
  html += "</div>";

  html += "<div class='card'><h2>👤 เซนเซอร์ตรวจจับคน</h2>";
  html += "<div class='status-line'>สถานะ: <span class='" + String(pirDetected ? "ok" : "warn") + "'>" + String(pirDetected ? "✅ ตรวจพบคน" : "⚠️ ไม่พบคน") + "</span></div>";
  html += "<div class='status-line'>ระบบปิดอัตโนมัติ: <span class='ok'>" + String(autoShutdownEnabled ? "✅ เปิดใช้งาน" : "❌ ปิดใช้งาน") + "</span>" + String(pirHold ? " (กำลังพัก)" : "") + "</div>";
  html += "</div>";

  html += "<div class='card'><h2>💡 ควบคุมรีเลย์แยกช่อง (ON/OFF ตรง ไม่ใช้ Toggle)</h2>";
  for (int i = 0; i < 6; i++) {
    bool gpioHigh = digitalRead(RELAY_PINS[i]) == HIGH;
    html += "<div class='status-line'><b>Z" + String(i + 1) + " — " + String(CIRCUIT_NAMES[i]) + "</b><br>";
    html += "<span>Firmware: " + String(relayZone[i] ? "ON" : "OFF") + "</span>";
    html += " | <span>GPIO" + String(RELAY_PINS[i]) + " อ่านกลับ: " + String(gpioHigh ? "HIGH" : "LOW") + "</span><br>";
    html += "<form method='POST' action='/relay' style='display:inline-block;margin:4px 4px 4px 0;'>";
    html += "<input type='hidden' name='zone' value='" + String(i) + "'><input type='hidden' name='state' value='ON'>";
    html += "<button type='submit' class='btn btn-sm btn-green'>เปิด Z" + String(i + 1) + "</button></form>";
    html += "<form method='POST' action='/relay' style='display:inline-block;margin:4px 0;'>";
    html += "<input type='hidden' name='zone' value='" + String(i) + "'><input type='hidden' name='state' value='OFF'>";
    html += "<button type='submit' class='btn btn-sm btn-red'>ปิด Z" + String(i + 1) + "</button></form></div>";
  }
  html += "<small>GPIO HIGH/LOW เป็นค่าอ่านจากขา ESP32 ไม่ใช่การยืนยันหน้าสัมผัสรีเลย์</small></div>";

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
  server.send(200, "text/html", html);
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
  const bool targetState = (stateArg == "ON");
  const bool ok = setRelayZoneSrc(zone, targetState, SRC_MANUAL);
  Serial.printf("[WEB] Z%d = %s %s\n", zone + 1, stateArg.c_str(), ok ? "APPLIED" : "REJECTED");
  if (!ok) {
    server.send(409, "text/plain; charset=utf-8", "บอร์ดปฏิเสธคำสั่ง (ตรวจ Safety/สถานะควบคุม)");
    return;
  }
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
  server.send(200, "text/html", html);
}

void handleStatus() {
  if (!requireAuth()) return;
  String html = pageStart("สถานะระบบ");
  html += "<h1>📊 สถานะระบบ " + String(DEVICE_ID) + "</h1>";
  html += "<div class='status-line'><b>บทบาท:</b> " + String(DEVICE_ROLE) + " | กำลังควบคุม: " + String(systemState.iAmInControl ? "ใช่" : "ไม่ใช่") + "</div>";
  html += "<div class='status-line'><b>สถานะ:</b> " + errCode + "</div>";
  html += "<div class='status-line'><b>Heartbeat UART:</b> " + String(link17Ack ? "ACK" : "ยังไม่ยืนยัน") + " | <b>ACK:</b> " + String(link18Ack ? "ACK" : "ยังไม่ยืนยัน") + "</div>";
  html += "<div class='status-line'><b>🌡️ อุณหภูมิ:</b> " + fmtVal(tC, 1, "°C") + "</div>";
  html += "<div class='status-line'><b>💧 ความชื้น:</b> " + fmtVal(hR, 0, "%") + "</div>";
  html += "<div class='status-line'><b>👤 ตรวจพบคน:</b> " + String(pirDetected ? "ใช่" : "ไม่พบ") + "</div>";
  html += "<div class='status-line'><b>⚡ แรงดัน:</b> " + fmtVal(voltageLN, 0, " V") + " | กำลังไฟ(ประมาณ): " + fmtVal(powerKW, 2, " kW") + "</div>";
  html += "<div class='status-line'><b>⚡ กระแส L1/L2/L3:</b> " + fmtVal(currentL1, 1, "") + " / " + fmtVal(currentL2, 1, "") + " / " + fmtVal(currentL3, 1, "") + " A</div>";
  html += "<div class='status-line'><b>เวลา:</b> " + String(timeSynced ? "ซิงค์แล้ว" : "ยังไม่ซิงค์") + " | คลาวด์: " + String(cloudOnline ? "ปกติ" : "ขัดข้อง") + "</div>";
  html += "<div class='status-line'><b>💡 สถานะวงจรและขา Relay:</b><br>";
  for (int i = 0; i < 6; i++) {
    bool pinHigh = (digitalRead(RELAY_PINS[i]) == HIGH);
    html += "Z" + String(i + 1) + " / GPIO" + String(RELAY_PINS[i]);
    html += " — คำสั่ง: " + String(relayZone[i] ? "เปิด" : "ปิด");
    html += " | ระดับขา: " + String(pinHigh ? "HIGH" : "LOW") + "<br>";
  }
  html += "<small>หมายเหตุ: ระดับ HIGH/LOW คือสถานะสัญญาณที่ขา ESP32 ไม่ใช่การยืนยันหน้าสัมผัสรีเลย์</small>";
  html += "</div><a href='/' class='btn'>← กลับ</a></body></html>";
  server.send(200, "text/html", html);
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
  server.send(200, "text/html", html);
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
  server.send(200, "text/html", html);
}

void handleNotFound() {
  server.send(404, "text/plain", "Not found");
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

// OLED I2C address detection: keep the existing SDA=41 / SCL=42 pins.
// Wire is used only for a short address scan, then released before U8g2 SW-I2C starts.
void oledBeginWithAddressScan() {
  bool found3C = false;
  bool found3D = false;
  if (Wire.begin(SDA_PIN, SCL_PIN, 100000)) {
    for (uint8_t address = 0x08; address <= 0x77; ++address) {
      Wire.beginTransmission(address);
      if (Wire.endTransmission() == 0) {
        Serial.printf("[OLED] I2C device ACK at 0x%02X\n", address);
        if (address == 0x3C) found3C = true;
        if (address == 0x3D) found3D = true;
      }
    }
    Wire.end();
  } else {
    Serial.println("[OLED] I2C scan could not start on existing GPIO41/42");
  }

  // U8g2 expects the 7-bit address shifted left by one; set it before begin().
  if (found3C) {
    u8g2.setI2CAddress(0x3C << 1);
    Serial.println("[OLED] SSD1306 address selected: 0x3C");
  } else if (found3D) {
    u8g2.setI2CAddress(0x3D << 1);
    Serial.println("[OLED] SSD1306 address selected: 0x3D");
  } else {
    u8g2.setI2CAddress(0x3C << 1);
    Serial.println("[OLED] No ACK at 0x3C/0x3D; trying default 0x3C. Check controller/power/wiring if still blank.");
  }

  u8g2.begin();
  u8g2.clearBuffer();
  u8g2.setFont(u8g2_font_ncenB08_tr);
  u8g2.drawStr(4, 16, "SAFE-ELEC Ready!");
  u8g2.drawStr(4, 34, "OLED I2C check");
  u8g2.sendBuffer();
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

  oledBeginWithAddressScan();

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
  lastHumiOkMs = millis();
  Serial.println("[SENSORS] ✅ เซนเซอร์เริ่มทำงาน\n");

  xTaskCreatePinnedToCore(cloudTask, "cloud", 16384, NULL, 1, &cloudTaskHandle, 0);
  watchdogBegin();
}

// ==============================================================
// MAIN LOOP (ไม่มีการบล็อก)
// ==============================================================
void loop() {
  esp_task_wdt_reset();

  wifiTick();
  backupDiscoveryTick();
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