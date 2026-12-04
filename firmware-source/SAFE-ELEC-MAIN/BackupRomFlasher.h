#pragma once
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