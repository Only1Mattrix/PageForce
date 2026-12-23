// PageForce hub modem: a dumb USB-serial <-> LoRa bridge for FORCE frames.
// All FORCE logic (retries, acks, rosters) lives in the hub's Python.
//
// Serial line protocol, 115200 baud, one command per line:
//   host -> modem   PING                 -> PONG <board> <fw_version> <freq_mhz>
//                   INFO                 -> INFO role=modem board=.. fw=.. id=0 freq=..
//                   TX <hex>             -> TXOK | TXERR <code>
//                   FREQ?                -> FREQ <mhz>
//                   FREQ <mhz>           -> FREQ <mhz> | FREQERR <reason>
//                                           (saved in flash, applied at once)
//   modem -> host   RX <rssi> <snr> <hex>   (every frame heard)
//                   READY <board>           (after boot)
//                   # ...                   (log lines; hosts ignore them)
//
// The modem forwards every LoRa frame it hears; the hub filters by net_id.

#include <Arduino.h>
#include <SPI.h>
#include <RadioLib.h>
#include <Preferences.h>
#include "force_radio.h"
#include "force_protocol.h"
#include "pf_device.h"
#include "heltec_v4_fem.h"

static const unsigned FW_VERSION = PF_FW_VERSION;

static SPIClass loraSpi(HSPI);
static SX1262 radio = new Module(PF_LORA_NSS, PF_LORA_DIO1, PF_LORA_RESET, PF_LORA_BUSY, loraSpi);

static Preferences prefs;
static float freqMhz = force::RF_DEFAULT_FREQ_MHZ;

static volatile bool rxFlag = false;
static void IRAM_ATTR onDio1() { rxFlag = true; }

// ---------------------------------------------------------------- helpers

static int hexVal(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static int parseHex(const char* s, uint8_t* out, size_t maxLen) {
  size_t n = 0;
  while (*s == ' ') s++;
  while (s[0] && s[1] && n < maxLen) {
    int hi = hexVal(s[0]), lo = hexVal(s[1]);
    if (hi < 0 || lo < 0) return -1;
    out[n++] = (hi << 4) | lo;
    s += 2;
  }
  return (*s == '\0' || *s == '\r') ? (int)n : -1;
}

static void startRx() {
  v4fem::rx();
  rxFlag = false;
  int16_t st = radio.startReceive();
  if (st != RADIOLIB_ERR_NONE) Serial.printf("# startReceive failed: %d\n", st);
}

static void transmit(const uint8_t* buf, size_t len) {
  digitalWrite(PF_LED, HIGH);
  v4fem::tx();
  int16_t st = radio.transmit(buf, len);
  digitalWrite(PF_LED, LOW);
  if (st == RADIOLIB_ERR_NONE) Serial.println("TXOK");
  else Serial.printf("TXERR %d\n", st);
  startRx();
}

// ---------------------------------------------------------------- main

static char line[2 * force::MAX_PACKET + 16];
static size_t lineLen = 0;

static void handleLine(char* l) {
  if (strcmp(l, "PING") == 0) {
    Serial.printf("PONG %s %u %.3f\n", PF_BOARD_NAME, FW_VERSION, freqMhz);
  } else if (strcmp(l, "INFO") == 0 || strcmp(l, "info") == 0) {
    Serial.printf("INFO role=modem board=%s fw=%u id=0 freq=%.3f mac=%s\n", PF_BOARD_NAME, FW_VERSION, freqMhz, pfdev::mac());
  } else if (strcmp(l, "FREQ?") == 0) {
    Serial.printf("FREQ %.3f\n", freqMhz);
  } else if (strncmp(l, "FREQ ", 5) == 0) {
    float f = atof(l + 5);
    if (!force::validFreq(f)) {
      Serial.printf("FREQERR out-of-range %.3f-%.3f\n", force::RF_FREQ_MIN_MHZ, force::RF_FREQ_MAX_MHZ);
    } else if (radio.setFrequency(f) != RADIOLIB_ERR_NONE) {
      Serial.println("FREQERR radio");
    } else {
      freqMhz = f;
      prefs.putFloat("freq", f);
      startRx();
      Serial.printf("FREQ %.3f\n", freqMhz);
    }
  } else if (strncmp(l, "TX ", 3) == 0) {
    uint8_t buf[force::MAX_PACKET];
    int n = parseHex(l + 3, buf, sizeof(buf));
    if (n <= 0) Serial.println("TXERR bad-hex");
    else transmit(buf, n);
  } else if (l[0]) {
    Serial.printf("# unknown command: %s\n", l);
  }
}

void setup() {
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 2000) delay(10);

  pinMode(PF_LED, OUTPUT);
  digitalWrite(PF_LED, LOW);

  prefs.begin("pageforce", false);
  freqMhz = prefs.getFloat("freq", force::RF_DEFAULT_FREQ_MHZ);
  if (!force::validFreq(freqMhz)) freqMhz = force::RF_DEFAULT_FREQ_MHZ;

  v4fem::init();
  loraSpi.begin(PF_LORA_SCLK, PF_LORA_MISO, PF_LORA_MOSI, PF_LORA_NSS);

  int16_t st = force::radioBegin(radio, PF_TX_POWER, freqMhz);
  if (st != RADIOLIB_ERR_NONE) {
    // Blink fast forever so a failed radio is obvious on the bench.
    for (;;) {
      Serial.printf("# radio init failed: %d\n", st);
      digitalWrite(PF_LED, !digitalRead(PF_LED));
      delay(1000);
    }
  }
  radio.setPacketReceivedAction(onDio1);
  startRx();
  Serial.printf("READY %s %.3f\n", PF_BOARD_NAME, freqMhz);
}

void loop() {
  if (rxFlag) {
    rxFlag = false;
    uint8_t buf[255];
    size_t len = radio.getPacketLength();
    if (len > sizeof(buf)) len = sizeof(buf);
    int16_t st = radio.readData(buf, len);
    if (st == RADIOLIB_ERR_NONE) {
      Serial.printf("RX %d %d ", (int)radio.getRSSI(), (int)radio.getSNR());
      for (size_t i = 0; i < len; i++) Serial.printf("%02X", buf[i]);
      Serial.println();
    } else if (st == RADIOLIB_ERR_CRC_MISMATCH) {
      Serial.println("# rx crc error");
    }
    startRx();
  }

  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      line[lineLen] = '\0';
      if (lineLen && line[lineLen - 1] == '\r') line[lineLen - 1] = '\0';
      handleLine(line);
      lineLen = 0;
    } else if (lineLen < sizeof(line) - 1) {
      line[lineLen++] = c;
    }
  }
}
