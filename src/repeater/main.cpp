// PageForce repeater for the Heltec WiFi LoRa 32 V4: relays FORCE frames so
// pagers out of the hub's direct range still get pages.
//
// Relay rule (managed flooding): for every FORCE frame heard that
//   - is on our net_id and FORCE version,
//   - wasn't sent by this repeater,
//   - hasn't been seen before (by src + seq), and
//   - has hops > 0,
// wait a short random delay, check the channel is clear, then rebroadcast it
// with hops - 1 and via = this repeater's address. Frames keep their original
// src, so the hub and pagers can't tell a relayed copy from the original
// except by `via`.
//
// Serial console (115200), for setup:
//   id <n>       repeater number 1-255 (address 0x0F00 + n, shown as R<n>)
//   freq <MHz>   FORCE frequency, must match the hub
//   info         settings and counters
//   verbose      toggle a log line for every relayed frame
//
// Screen (fw 7): the hub's signal, frames heard and relayed, pagers nearby and
// battery, for placing the repeater. It stays on for 10 minutes after power-up,
// then turns off to save the battery; press PRG to show it for 2 minutes.

#include <Arduino.h>
#include <SPI.h>
#include <RadioLib.h>
#include <Preferences.h>
#include "force_radio.h"
#include "force_protocol.h"
#include "pf_device.h"
#include "heltec_v4_fem.h"
#include "pf_repeater_screen.h"

static const uint8_t FW_VERSION = PF_FW_VERSION;

static SPIClass loraSpi(HSPI);
static SX1262 radio = new Module(PF_LORA_NSS, PF_LORA_DIO1, PF_LORA_RESET, PF_LORA_BUSY, loraSpi);
static Preferences prefs;

static volatile bool rxFlag = false;
static void IRAM_ATTR onDio1() { rxFlag = true; }

// ---------------------------------------------------------------- state

static uint8_t  repeaterNum = 1;
static uint16_t myAddr = force::REPEATER_BASE + 1;
static float    freqMhz = force::RF_DEFAULT_FREQ_MHZ;
static uint16_t txSeq = 0;
static int16_t  lastRssi = 0;
static bool     verbose = true;

static uint32_t relayed = 0, dropped = 0, heard = 0;
static force::DupCache<64> dups;

// Frames waiting for their relay slot
struct Pending {
  bool     used;
  uint8_t  len;
  uint8_t  tries;
  uint32_t sendAt;
  uint8_t  buf[force::MAX_PACKET];
};
static Pending queue[6];

// ---------------------------------------------------------------- screen
static const uint32_t SCREEN_BOOT_MS = 10UL * 60 * 1000;   // on for placing it after power-up
static const uint32_t SCREEN_WAKE_MS = 2UL * 60 * 1000;    // after a PRG press
static const int PRG_BUTTON = 0;
static pfrep::State scr;
static uint32_t screenUntil = 0, bootUntil = 0;
static bool screenOn = true;

// pagers heard recently (directly or through another repeater)
struct Seen { uint16_t addr; uint32_t at; };
static Seen pagersSeen[96];
static const uint32_t PAGER_WINDOW_MS = 15UL * 60 * 1000;

static void notePager(uint16_t a) {
  uint32_t now = millis();
  Seen* oldest = &pagersSeen[0];
  for (Seen& p : pagersSeen) {
    if (p.addr == a) { p.at = now; return; }
    if (p.at < oldest->at) oldest = &p;
  }
  oldest->addr = a;
  oldest->at = now;
}

static int pagersRecent() {
  int n = 0;
  for (const Seen& p : pagersSeen)
    if (p.addr && millis() - p.at < PAGER_WINDOW_MS) n++;
  return n;
}

static uint16_t batteryMv();

static void updateScreen() {
  if (!pfoled::present) return;
  uint32_t now = millis();
  // PRG button (active low): show the screen again
  static bool wasDown = false;
  bool down = digitalRead(PRG_BUTTON) == LOW;
  if (down && !wasDown) screenUntil = now + SCREEN_WAKE_MS;
  wasDown = down;
  bool want = (int32_t)(screenUntil - now) > 0 || scr.mode == pfrep::ERROR;
  if (want != screenOn) { pfoled::power(want); screenOn = want; }
  if (!screenOn) return;

  static uint32_t lastDraw = 0, lastSig = 0, lastBatt = 0;
  if (now - lastDraw < 60) return;
  lastDraw = now;
  if (scr.mode == pfrep::BOOT && now >= bootUntil) scr.mode = pfrep::RUN;
  if (!lastBatt || now - lastBatt > 20000) { scr.battMv = batteryMv(); lastBatt = now; }
  scr.pagers = pagersRecent();
  bool litTx = now - scr.lastTx < pfscreen::FLASH_MS, litRx = now - scr.lastRx < pfscreen::FLASH_MS;
  uint32_t sig = (uint32_t)scr.mode * 2654435761u ^ scr.rx * 40503u ^ scr.tx * 9973u ^ (litTx << 1) ^
                 (litRx << 2) ^ (uint32_t)scr.pagers << 20 ^ (uint32_t)(scr.hubRssi + 200) << 8 ^
                 scr.hubAt ^ (uint32_t)(scr.battMv / 50) << 24 ^ (now - scr.hubAt) / 15000 * 7919u;
  if (sig == lastSig) return;
  lastSig = sig;
  pfrep::draw(scr, now);
  pfoled::show();
}

static uint32_t nextStatusAt = 0;
static const uint32_t STATUS_PERIOD_MS = 60000;

// ---------------------------------------------------------------- hardware

static void led(bool on) { digitalWrite(PF_LED, on ? HIGH : LOW); }

static uint16_t batteryMv() {
  if (PF_VBAT_CTRL >= 0) { digitalWrite(PF_VBAT_CTRL, HIGH); delay(5); }
  uint32_t mv = 0;
  for (int i = 0; i < 4; i++) mv += analogReadMilliVolts(PF_VBAT_ADC);
  if (PF_VBAT_CTRL >= 0) digitalWrite(PF_VBAT_CTRL, LOW);
  return (uint16_t)((mv / 4) * PF_VBAT_MULT);   // ~0 or noise when on USB with no battery
}

// ---------------------------------------------------------------- radio

static void startRx() {
  v4fem::rx();
  rxFlag = false;
  radio.startReceive();
}

static bool transmitRaw(const uint8_t* buf, size_t len) {
  led(true);
  v4fem::tx();
  int16_t st = radio.transmit(buf, len);
  led(false);
  startRx();
  if (st != RADIOLIB_ERR_NONE) Serial.printf("# tx failed: %d\n", st);
  return st == RADIOLIB_ERR_NONE;
}

// Listen-before-talk: true if no LoRa preamble is on the air right now.
static bool channelClear() {
  v4fem::rx();
  int16_t st = radio.scanChannel();
  startRx();
  return st == RADIOLIB_CHANNEL_FREE;
}

static void sendStatus() {
  uint8_t buf[force::MAX_PACKET];
  size_t n = force::writeHeader(buf, force::T_STATUS, myAddr, force::ADDR_HUB, txSeq++);
  force::put16(buf + n, batteryMv());       n += 2;
  force::put32(buf + n, millis() / 1000);   n += 4;
  force::put16(buf + n, (uint16_t)lastRssi); n += 2;
  buf[n++] = FW_VERSION;
  force::put32(buf + n, relayed);           n += 4;
  dups.seen(myAddr, txSeq - 1, millis());   // don't relay our own echo
  transmitRaw(buf, n);
}

// ---------------------------------------------------------------- relay

static void queueRelay(const uint8_t* buf, size_t len, const force::Header& h) {
  for (Pending& p : queue) {
    if (p.used) continue;
    p.used = true;
    p.len = len;
    p.tries = 0;
    memcpy(p.buf, buf, len);
    p.buf[force::OFF_HOPS] = h.hops - 1;
    force::put16(p.buf + force::OFF_VIA, myAddr);
    // 10-60 ms: quick enough to land before the pager's 120 ms+ reply, and
    // random so two repeaters hearing the same frame rarely collide.
    p.sendAt = millis() + 10 + (esp_random() % 50);
    return;
  }
  dropped++;
  Serial.println("# relay queue full, frame dropped");
}

static void serviceQueue() {
  for (Pending& p : queue) {
    if (!p.used || (int32_t)(millis() - p.sendAt) < 0) continue;
    if (!channelClear() && p.tries < 4) {
      p.tries++;
      p.sendAt = millis() + 20 + (esp_random() % 60);   // busy: back off and retry
      continue;
    }
    force::Header h;
    memcpy(&h, p.buf, force::HEADER_LEN);
    if (transmitRaw(p.buf, p.len)) {
      relayed++;
      scr.tx = relayed;
      scr.lastTx = millis();
      if (verbose)
        Serial.printf("# relayed type=%u src=%u dst=%u seq=%u hops_left=%u\n",
                      h.type, h.src, h.dst, h.seq, h.hops);
    } else {
      dropped++;
    }
    p.used = false;
  }
}

static void handleFrame(const uint8_t* buf, size_t len, int16_t rssi) {
  force::Header h;
  if (!force::parseHeader(buf, len, h)) return;   // not FORCE, or another network
  heard++;
  lastRssi = rssi;
  scr.rx = heard;
  scr.lastRx = millis();
  // the hub, heard directly (its air beacon every 30 s, or anything it sends)
  if (h.src == force::ADDR_HUB && h.via == force::VIA_DIRECT) {
    scr.hubRssi = rssi;
    scr.hubAt = millis();
    if (!scr.hubAt) scr.hubAt = 1;
  }
  if (force::isPager(h.src)) notePager(h.src);
  if (h.src == myAddr) return;                    // our own frame, relayed back
  if (dups.seen(h.src, h.seq, millis())) return;  // already relayed (or queued)
  if (h.hops == 0) return;                        // out of hops
  if (len > force::MAX_PACKET) return;
  queueRelay(buf, len, h);
}

// ---------------------------------------------------------------- console

static void setRepeaterNum(uint8_t n) {
  repeaterNum = n;
  myAddr = force::REPEATER_BASE + n;
  scr.num = n;
}

static void handleConsole(char* l) {
  if (strncmp(l, "id ", 3) == 0) {
    long v = atol(l + 3);
    if (v < 1 || v > 255) { Serial.println("# id must be 1-255"); return; }
    setRepeaterNum((uint8_t)v);
    prefs.putUChar("id", repeaterNum);
    Serial.printf("# repeater set to R%u (address %u)\n", repeaterNum, myAddr);
  } else if (strncmp(l, "freq ", 5) == 0) {
    float f = atof(l + 5);
    if (!force::validFreq(f)) {
      Serial.printf("# freq must be %.2f-%.2f MHz\n", force::RF_FREQ_MIN_MHZ, force::RF_FREQ_MAX_MHZ);
      return;
    }
    if (radio.setFrequency(f) != RADIOLIB_ERR_NONE) { Serial.println("# radio rejected that frequency"); return; }
    freqMhz = f;
    scr.freq = f;
    prefs.putFloat("freq", f);
    startRx();
    Serial.printf("# frequency set to %.3f MHz\n", freqMhz);
  } else if (strcmp(l, "info") == 0) {
    Serial.printf("# PageForce repeater R%u (addr %u) fw=%u board=%s freq=%.3f\n",
                  repeaterNum, myAddr, FW_VERSION, PF_BOARD_NAME, freqMhz);
    Serial.printf("# heard=%lu relayed=%lu dropped=%lu last_rssi=%d batt=%umV uptime=%lus\n",
                  (unsigned long)heard, (unsigned long)relayed, (unsigned long)dropped,
                  lastRssi, batteryMv(), (unsigned long)(millis() / 1000));
    Serial.printf("INFO role=repeater board=%s fw=%u id=%u freq=%.3f batt=%u mac=%s\n",
                  PF_BOARD_NAME, FW_VERSION, repeaterNum, freqMhz, batteryMv(), pfdev::mac());
  } else if (strcmp(l, "verbose") == 0) {
    verbose = !verbose;
    Serial.printf("# verbose %s\n", verbose ? "on" : "off");
  } else if (l[0]) {
    Serial.println("# commands: id <n> | freq <MHz> | info | verbose");
  }
}

// ---------------------------------------------------------------- main

void setup() {
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 2000) delay(10);

  pinMode(PF_LED, OUTPUT);
  led(false);
  if (PF_VBAT_CTRL >= 0) { pinMode(PF_VBAT_CTRL, OUTPUT); digitalWrite(PF_VBAT_CTRL, LOW); }

  prefs.begin("pageforce", false);
  setRepeaterNum(prefs.getUChar("id", 1));
  freqMhz = prefs.getFloat("freq", force::RF_DEFAULT_FREQ_MHZ);
  if (!force::validFreq(freqMhz)) freqMhz = force::RF_DEFAULT_FREQ_MHZ;

  pinMode(PRG_BUTTON, INPUT_PULLUP);
  scr.freq = freqMhz;
  scr.fw = FW_VERSION;
  if (pfoled::begin()) {
    pfrep::draw(scr, 0);                 // BOOT: logo and repeater number
    pfoled::show();
    bootUntil = millis() + 1500;
    screenUntil = millis() + SCREEN_BOOT_MS;
  } else {
    Serial.println("# no OLED found");
  }

  v4fem::init();
  loraSpi.begin(PF_LORA_SCLK, PF_LORA_MISO, PF_LORA_MOSI, PF_LORA_NSS);
  int16_t st = force::radioBegin(radio, PF_TX_POWER, freqMhz);
  if (st != RADIOLIB_ERR_NONE) {
    scr.mode = pfrep::ERROR;
    scr.error = st;
    pfrep::draw(scr, 0);
    pfoled::show();
    for (;;) {
      Serial.printf("# radio init failed: %d\n", st);
      led(true); delay(100); led(false); delay(900);
    }
  }
  radio.setPacketReceivedAction(onDio1);
  startRx();

  Serial.printf("# PageForce repeater R%u ready on %.3f MHz (%s)\n", repeaterNum, freqMhz, PF_BOARD_NAME);
  // Three blinks: powered up and relaying.
  for (int i = 0; i < 3; i++) { led(true); delay(120); led(false); delay(120); }
  memset(pagersSeen, 0, sizeof(pagersSeen));
  nextStatusAt = millis() + 2000 + (esp_random() % 3000);
}

void loop() {
  if (rxFlag) {
    rxFlag = false;
    uint8_t buf[255];
    size_t len = radio.getPacketLength();
    if (len > sizeof(buf)) len = sizeof(buf);
    int16_t st = radio.readData(buf, len);
    int16_t rssi = (int16_t)radio.getRSSI();
    startRx();
    if (st == RADIOLIB_ERR_NONE) handleFrame(buf, len, rssi);
  }

  serviceQueue();

  if ((int32_t)(millis() - nextStatusAt) >= 0) {
    sendStatus();
    nextStatusAt = millis() + STATUS_PERIOD_MS + (esp_random() % 10000);
  }

  static char line[64];
  static size_t n = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') { line[n] = '\0'; if (n) handleConsole(line); n = 0; }
    else if (n < sizeof(line) - 1) line[n++] = c;
  }

  updateScreen();
}
