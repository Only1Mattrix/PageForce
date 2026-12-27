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
//                   HUB <pagers> <open>  (no reply) heartbeat from the hub
//                                           software, every few seconds; the
//                                           OLED shows "Hub connected" while
//                                           they keep coming (fw 7+)
//                   BYE                  (no reply) the hub software is closing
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
#include "pf_modem_screen.h"

static const unsigned FW_VERSION = PF_FW_VERSION;

static SPIClass loraSpi(HSPI);
static SX1262 radio = new Module(PF_LORA_NSS, PF_LORA_DIO1, PF_LORA_RESET, PF_LORA_BUSY, loraSpi);

static Preferences prefs;
static float freqMhz = force::RF_DEFAULT_FREQ_MHZ;

// ---------------------------------------------------------------- screen
// "Connected" means the hub software is talking to us: a heartbeat, PING or TX
// in the last HUB_TIMEOUT_MS. (INFO doesn't count: the setup station sends it
// when scanning USB.)
static const uint32_t HUB_TIMEOUT_MS = 15000;
static const uint32_t DIM_AFTER_MS = 5UL * 60 * 1000;    // no pages sent: dim, against burn-in
static pfscreen::State scr;
static uint32_t lastHost = 0, lastBright = 0, bootUntil = 0;
static bool dimmed = false;

static void hostSeen() { lastHost = millis(); if (!lastHost) lastHost = 1; }

static void brighten() {
  lastBright = millis();
  if (dimmed) { pfoled::contrast(0xCF); dimmed = false; }
}

static void updateScreen() {
  if (!pfoled::present) return;
  static uint32_t lastDraw = 0, lastSig = 0;
  uint32_t now = millis();
  if (now - lastDraw < 60) return;
  lastDraw = now;
  pfscreen::Mode m = scr.mode;
  if (m != pfscreen::ERROR) {
    if (now < bootUntil) m = pfscreen::BOOT;
    else m = (lastHost && now - lastHost < HUB_TIMEOUT_MS) ? pfscreen::CONNECTED : pfscreen::WAITING;
  }
  if (m != scr.mode) { scr.mode = m; brighten(); }
  // shift the picture a pixel or two each minute, so nothing burns in
  static const int8_t SHIFT[][2] = {{0, 0}, {1, 0}, {2, 1}, {1, 1}};
  int k = (now / 60000) % 4;
  pfoled::ox = SHIFT[k][0] - 1;
  pfoled::oy = SHIFT[k][1];
  if (!dimmed && now - lastBright > DIM_AFTER_MS) { pfoled::contrast(0x0A); dimmed = true; }
  // redraw only when something visible changed
  bool litTx = now - scr.lastTx < pfscreen::FLASH_MS, litRx = now - scr.lastRx < pfscreen::FLASH_MS;
  uint32_t sig = (uint32_t)m * 2654435761u ^ scr.tx * 40503u ^ scr.rx * 9973u ^ (litTx << 1) ^ (litRx << 2) ^
                 (uint32_t)(scr.pagers + 7) << 20 ^ (uint32_t)k << 28 ^
                 (m == pfscreen::WAITING ? (now / 500) % 4 : 0) << 24;
  if (sig == lastSig) return;
  lastSig = sig;
  pfscreen::draw(scr, now);
  pfoled::show();
}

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
  scr.tx++;
  scr.lastTx = millis();
  hostSeen();
  brighten();
  if (st == RADIOLIB_ERR_NONE) Serial.println("TXOK");
  else Serial.printf("TXERR %d\n", st);
  startRx();
}

// ---------------------------------------------------------------- main

static char line[2 * force::MAX_PACKET + 16];
static size_t lineLen = 0;

static void handleLine(char* l) {
  if (strcmp(l, "PING") == 0) {
    hostSeen();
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
      scr.freq = f;
      prefs.putFloat("freq", f);
      startRx();
      Serial.printf("FREQ %.3f\n", freqMhz);
    }
  } else if (strncmp(l, "HUB", 3) == 0 && (l[3] == ' ' || l[3] == '\0')) {
    int pagers = -1, open = -1;
    sscanf(l + 3, "%d %d", &pagers, &open);
    scr.pagers = pagers;
    scr.openPages = open;
    hostSeen();
  } else if (strcmp(l, "BYE") == 0) {
    lastHost = 0;                    // straight back to "Waiting for the hub"
    scr.pagers = -1;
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

  scr.freq = freqMhz;
  scr.fw = FW_VERSION;
  if (pfoled::begin()) {
    pfscreen::draw(scr, 0);          // BOOT: the logo, while the radio starts
    pfoled::show();
    bootUntil = millis() + 1200;
    lastBright = millis();
  } else {
    Serial.println("# no OLED found");
  }

  v4fem::init();
  loraSpi.begin(PF_LORA_SCLK, PF_LORA_MISO, PF_LORA_MOSI, PF_LORA_NSS);

  int16_t st = force::radioBegin(radio, PF_TX_POWER, freqMhz);
  if (st != RADIOLIB_ERR_NONE) {
    // Blink forever, and say so on the screen, so a failed radio is obvious on the bench.
    scr.mode = pfscreen::ERROR;
    scr.error = st;
    pfscreen::draw(scr, 0);
    pfoled::show();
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
      scr.rx++;
      scr.lastRx = millis();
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

  updateScreen();
}
