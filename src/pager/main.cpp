// PageForce pager firmware for the Heltec Vision Master E290.
//
// Listens for FORCE frames addressed to its pager ID, shows pages on the
// e-paper, acknowledges receipt automatically (ACK_RX) and sends ACK_USER
// when the parent presses the button.
//
// Serial console (115200), for bench setup:
//   id <n>     set this pager's number (1-3839), saved in flash
//   freq <MHz> set the FORCE frequency (must match the hub), saved in flash
//   info       show ID, frequency, battery, last RSSI
//   test       draw a sample page without the radio
//
// An unassigned pager shows a QR code (PF:<number>) so the pager desk can
// scan its screen. Assigned pagers show the family instead. The assignment
// is kept in flash so a reboot mid-service doesn't lose it.

#include <Arduino.h>
#include <SPI.h>
#include <RadioLib.h>
#include <Preferences.h>
#include <heltec-eink-modules.h>
#include <qrcode.h>              // ESP-IDF QR encoder (built into the core)
#include "Fonts/FreeSansBold9pt7b.h"
#include "Fonts/FreeSansBold12pt7b.h"
#include "Fonts/FreeSansBold18pt7b.h"
#include "Fonts/FreeSansBold24pt7b.h"
#include "force_radio.h"
#include "force_protocol.h"
#include "pf_device.h"
#include "pf_bitmaps.h"
#include "pf_startup_e290.h"

static const uint8_t FW_VERSION = PF_FW_VERSION;

// The display library owns the global SPI object, so LoRa gets its own bus.
static SPIClass loraSpi(HSPI);
static SX1262 radio = new Module(PF_LORA_NSS, PF_LORA_DIO1, PF_LORA_RESET, PF_LORA_BUSY, loraSpi);
static EInkDisplay_VisionMasterE290 display;
static Preferences prefs;

static volatile bool rxFlag = false;
static void IRAM_ATTR onDio1() { rxFlag = true; }

// ---------------------------------------------------------------- state

static uint16_t myId = 1;
static float    freqMhz = force::RF_DEFAULT_FREQ_MHZ;
static uint16_t txSeq = 0;
static int16_t  lastRssi = 0;

enum Screen { SCR_IDLE, SCR_PAGE, SCR_ACKED, SCR_LOCATE, SCR_FIND };
static Screen   screen = SCR_IDLE;
static char     assignedTo[force::MAX_TEXT + 1] = "";

static bool     pageActive = false;   // a page is showing
static bool     pageAcked  = false;   // the parent pressed the button
static uint16_t pageMsgId  = 0;
static uint8_t  pageKind = force::K_PAGE;
static char     pageText[force::MAX_TEXT + 1] = "";
static uint32_t pageShownAt = 0;
static uint32_t lastReminder = 0;

static force::DupCache<> dups;       // copies arriving direct and via repeaters

// Find my pager. A pager being looked for beacons at low power and shows
// "we're looking for you"; a security pager in finder mode turns those
// beacons' signal strength into a hotter/colder meter.
#ifndef PF_LOCATE_POWER
#define PF_LOCATE_POWER 0
#endif
static uint32_t locateUntil = 0;               // 0 = not being looked for
static uint32_t nextBeaconAt = 0, nextLocatePulse = 0;
static char     locateText[force::MAX_TEXT + 1] = "";
static uint16_t findTarget = 0;                // 0 = not finding anyone
static uint32_t findUntil = 0, findNextDraw = 0, findLastBeacon = 0;
static char     findText[force::MAX_TEXT + 1] = "";
static float    findEma = 0;                   // smoothed beacon RSSI (dBm)
static float    findHist[4] = {0, 0, 0, 0};    // findEma once a second, for the trend
static uint8_t  findDraws = 0;

static uint32_t nextStatusAt = 0;
static uint32_t statusDueAt = 0;     // a prompt STATUS after ASSIGN/CLEAR (0 = none)
static const uint32_t STATUS_PERIOD_MS = 60000;
static const uint32_t REMINDER_MS      = 30000;

// ---------------------------------------------------------------- hardware

static void led(bool on) {
  if (PF_LED >= 0) digitalWrite(PF_LED, on ? HIGH : LOW);
}

static void vibe(bool on) {
  if (PF_VIBE >= 0) digitalWrite(PF_VIBE, on ? HIGH : LOW);
}

// Pattern: emergency pages get three pulses, everything else two.
static void alertPulse(uint8_t kind) {
  int pulses = force::isUrgent(kind) ? 3 : 2;
  for (int i = 0; i < pulses; i++) {
    led(true); vibe(true);  delay(250);
    led(false); vibe(false); delay(150);
  }
}

static uint16_t batteryMv() {
  digitalWrite(PF_VBAT_CTRL, HIGH);
  delay(5);
  uint32_t mv = analogReadMilliVolts(PF_VBAT_ADC);
  digitalWrite(PF_VBAT_CTRL, LOW);
  return (uint16_t)(mv * 4.9f * 1.03f);   // divider ratio, per Meshtastic's E290 variant
}

// ---------------------------------------------------------------- radio

static void startRx() {
  rxFlag = false;
  radio.startReceive();
}

static void sendFrame(uint8_t type, const uint8_t* payload, size_t plen) {
  uint8_t buf[force::MAX_PACKET];
  size_t n = force::writeHeader(buf, type, myId, force::ADDR_HUB, txSeq++);
  if (plen) { memcpy(buf + n, payload, plen); n += plen; }
  int16_t st = radio.transmit(buf, n);
  if (st != RADIOLIB_ERR_NONE) Serial.printf("# tx failed: %d\n", st);
  startRx();
}

// Wait 120-300 ms before replying. A repeater relays the frame we just
// heard within ~10-130 ms, so this keeps our reply from colliding with that
// relay; the randomness keeps pagers answering a broadcast apart.
static void replyJitter() { delay(120 + (esp_random() % 180)); }

static void sendAckRx(uint16_t msgId, int16_t rssi, int8_t snr) {
  uint8_t p[5];
  force::put16(p, msgId);
  force::put16(p + 2, (uint16_t)rssi);
  p[4] = (uint8_t)snr;
  replyJitter();
  sendFrame(force::T_ACK_RX, p, sizeof(p));
}

static void sendAckUser(uint16_t msgId) {
  uint8_t p[2];
  force::put16(p, msgId);
  sendFrame(force::T_ACK_USER, p, sizeof(p));
}

static void sendStatus() {
  uint8_t p[10];
  force::put16(p, batteryMv());
  force::put32(p + 2, millis() / 1000);
  force::put16(p + 6, (uint16_t)lastRssi);
  p[8] = FW_VERSION;
  p[9] = assignedTo[0] ? force::SF_ASSIGNED : 0;   // lets the hub confirm / repair assignments
  sendFrame(force::T_STATUS, p, sizeof(p));
}

// Reply to ASSIGN/CLEAR with a STATUS shortly after, so the pager desk can show
// "on the pager". Delayed past the hub's second copy so the two don't collide.
static void scheduleStatus() { statusDueAt = millis() + 500 + (esp_random() % 400); }

// ---------------------------------------------------------------- display

// Word-wraps text into the box, picking the largest font that fits.
static void drawWrapped(const char* text, int16_t x, int16_t y, int16_t w, int16_t h) {
  const GFXfont* fonts[] = {&FreeSansBold24pt7b, &FreeSansBold18pt7b,
                            &FreeSansBold12pt7b, &FreeSansBold9pt7b};
  for (const GFXfont* f : fonts) {
    display.setFont(f);
    int16_t bx, by; uint16_t bw, bh;
    display.getTextBounds("Ag", 0, 0, &bx, &by, &bw, &bh);
    int16_t lineH = bh + 4;
    int maxLines = h / lineH;
    if (maxLines < 1) continue;

    // Build lines greedily.
    char lines[6][force::MAX_TEXT + 1];
    int nLines = 0;
    char cur[force::MAX_TEXT + 1] = "";
    bool fits = true;
    const char* p = text;
    while (*p && fits) {
      // next word, including a '-' separator as its own word
      char word[force::MAX_TEXT + 1];
      int wl = 0;
      while (*p == ' ') p++;
      while (*p && *p != ' ' && wl < force::MAX_TEXT) word[wl++] = *p++;
      word[wl] = '\0';
      if (!wl) break;

      char trial[2 * force::MAX_TEXT + 2];
      snprintf(trial, sizeof(trial), "%s%s%s", cur, cur[0] ? " " : "", word);
      display.getTextBounds(trial, 0, 0, &bx, &by, &bw, &bh);
      if (bw <= w) {
        strncpy(cur, trial, force::MAX_TEXT); cur[force::MAX_TEXT] = '\0';
      } else {
        display.getTextBounds(word, 0, 0, &bx, &by, &bw, &bh);
        if (bw > w || nLines >= maxLines - 1 || nLines >= 5) { fits = false; break; }
        strcpy(lines[nLines++], cur);
        strcpy(cur, word);
      }
    }
    if (fits && cur[0]) {
      if (nLines >= maxLines || nLines >= 6) fits = false;
      else strcpy(lines[nLines++], cur);
    }
    if (!fits) continue;

    // Vertically centre the block.
    int16_t top = y + (h - nLines * lineH) / 2;
    for (int i = 0; i < nLines; i++) {
      display.getTextBounds(lines[i], 0, 0, &bx, &by, &bw, &bh);
      display.setCursor(x + (w - bw) / 2 - bx, top + i * lineH - by + 2);
      display.print(lines[i]);
    }
    return;
  }
  // Nothing fit: fall back to the smallest font, unwrapped.
  display.setFont(&FreeSansBold9pt7b);
  display.setCursor(x, y + 16);
  display.print(text);
}

static void drawHeader(const char* right) {
  display.fillRect(0, 0, display.width(), 22, BLACK);
  display.setTextColor(WHITE);
  display.setFont(&FreeSansBold9pt7b);
  char left[24];
  snprintf(left, sizeof(left), "PAGER %02u", myId);
  display.setCursor(4, 16);
  display.print(left);
  if (right && right[0]) {
    int16_t bx, by; uint16_t bw, bh;
    display.getTextBounds(right, 0, 0, &bx, &by, &bw, &bh);
    display.setCursor(display.width() - bw - 6, 16);
    display.print(right);
  }
  display.setTextColor(BLACK);
}

static void drawFooter(const char* text, uint16_t ink = BLACK) {
  display.setFont(&FreeSansBold9pt7b);
  display.setTextColor(ink);
  int16_t bx, by; uint16_t bw, bh;
  display.getTextBounds(text, 0, 0, &bx, &by, &bw, &bh);
  int16_t y = display.height() - 6;
  display.drawLine(0, y - bh - 6, display.width(), y - bh - 6, ink);
  display.setCursor((display.width() - bw) / 2 - bx, y);
  display.print(text);
  display.setTextColor(BLACK);
}

// Header label and icon for each message kind (matches the teacher app).
static const char* kindLabel(uint8_t kind) {
  switch (kind) {
    case force::K_EMERGENCY: return "EMERGENCY";
    case force::K_CLOTHES:   return "NEEDS CLOTHES";
    case force::K_GENERAL:   return "MESSAGE";
    case force::K_SECURITY:  return "SECURITY";
    case force::K_SECURITY_EMERGENCY: return "SECURITY ALERT";
    default:                 return "PAGE";
  }
}

static void drawKindIcon(uint8_t kind, int16_t x, int16_t y, uint16_t ink) {
  switch (kind) {
    case force::K_EMERGENCY: display.drawBitmap(x, y, pfbmp::ICON_EMERGENCY, pfbmp::ICON_EMERGENCY_W, pfbmp::ICON_EMERGENCY_H, ink); break;
    case force::K_CLOTHES:   display.drawBitmap(x, y, pfbmp::ICON_CLOTHES, pfbmp::ICON_CLOTHES_W, pfbmp::ICON_CLOTHES_H, ink); break;
    case force::K_GENERAL:   display.drawBitmap(x, y, pfbmp::ICON_GENERAL, pfbmp::ICON_GENERAL_W, pfbmp::ICON_GENERAL_H, ink); break;
    case force::K_SECURITY:
    case force::K_SECURITY_EMERGENCY:
                             display.drawBitmap(x, y, pfbmp::ICON_SECURITY, pfbmp::ICON_SECURITY_W, pfbmp::ICON_SECURITY_H, ink); break;
    default:                 display.drawBitmap(x, y, pfbmp::ICON_PAGE, pfbmp::ICON_PAGE_W, pfbmp::ICON_PAGE_H, ink); break;
  }
}

// QR drawing: esp_qrcode_generate calls back with no user pointer, so the
// position goes through statics.
static int16_t qrX = 0, qrY = 0, qrScale = 5;
static void drawQrCallback(esp_qrcode_handle_t q) {
  int n = esp_qrcode_get_size(q);
  for (int y = 0; y < n; y++)
    for (int x = 0; x < n; x++)
      if (esp_qrcode_get_module(q, x, y))
        display.fillRect(qrX + x * qrScale, qrY + y * qrScale, qrScale, qrScale, BLACK);
}

// "PF:0012" - upper case + digits + ':' encodes in QR alphanumeric mode,
// which fits version 1 (21x21) even at high error correction.
static void pagerToken(char* out, size_t n) { snprintf(out, n, "PF:%04u", myId); }

static bool drawPagerQr(int16_t x, int16_t y, int16_t scale) {
  char token[12];
  pagerToken(token, sizeof(token));
  qrX = x; qrY = y; qrScale = scale;
  esp_qrcode_config_t cfg = ESP_QRCODE_CONFIG_DEFAULT();
  cfg.display_func = drawQrCallback;
  cfg.max_qrcode_version = 2;
  cfg.qrcode_ecc_level = ESP_QRCODE_ECC_HIGH;
  return esp_qrcode_generate(&cfg, token) == ESP_OK;
}

static void drawPagerNumber(int16_t tx) {
  int16_t bx, by; uint16_t bw, bh;
  display.setTextColor(BLACK);
  display.setFont(&FreeSansBold9pt7b);
  display.setCursor(tx, 26);
  display.print("PAGER");
  char num[8];
  snprintf(num, sizeof(num), "%02u", myId);
  display.setFont(&FreeSansBold24pt7b);
  display.getTextBounds(num, 0, 0, &bx, &by, &bw, &bh);
  display.setCursor(tx - bx, 32 - by);
  display.print(num);
}

// Idle screen.
//  Unassigned: QR code + number + "Ready to assign" - a pager showing a QR is
//              free to hand out, and the desk scans the screen itself.
//  Assigned:   the PageForce mark (icon alone, per the brand guide), the
//              number and the family it belongs to.
static void showIdle() {
  display.fastmodeOff();
  display.clearMemory();
  if (assignedTo[0]) {
    const int16_t markX = 8, markY = (display.height() - pfbmp::MARK_H) / 2;
    display.drawBitmap(markX, markY, pfbmp::MARK, pfbmp::MARK_W, pfbmp::MARK_H, BLACK);
    const int16_t tx = markX + pfbmp::MARK_W + 14, tw = display.width() - tx - 6;
    drawPagerNumber(tx);
    drawWrapped(assignedTo, tx, 68, tw, 58);   // room for two lines: "Smith - Emma, Noah"
  } else {
    // 21 modules x 5 px = 105 px; the white border around it is the quiet zone.
    const int16_t scale = 5, side = 21 * scale;
    const int16_t qx = 12, qy = (display.height() - side) / 2;
    if (!drawPagerQr(qx, qy, scale)) Serial.println("# QR encode failed");
    const int16_t tx = qx + side + 16;
    drawPagerNumber(tx);
    display.setFont(&FreeSansBold12pt7b);
    display.setCursor(tx, 98);
    display.print("Ready to");
    display.setCursor(tx, 120);
    display.print("assign");
  }
  display.update();
  screen = SCR_IDLE;
}

// A page: kind in the header, its icon beside the message. Emergencies are
// drawn inverted (white on black) so they stand out on a monochrome screen.
static void drawMessageScreen(const char* header, const char* text, uint8_t kind,
                              const char* footer, bool inverted) {
  bool urgent = inverted;
  uint16_t ink = urgent ? WHITE : BLACK;
  if (urgent) display.fillScreen(BLACK);
  drawHeader(header);
  if (urgent) display.drawLine(0, 22, display.width(), 22, WHITE);   // keep the header edge visible
  const int16_t iconX = 6, iconY = 26 + (72 - pfbmp::ICON_PAGE_H) / 2;
  drawKindIcon(kind, iconX, iconY, ink);
  display.setTextColor(ink);
  const int16_t tx = iconX + pfbmp::ICON_PAGE_W + 8;
  drawWrapped(text, tx, 26, display.width() - tx - 6, 72);
  drawFooter(footer, ink);
  display.setTextColor(BLACK);
}

static void drawPageScreen(const char* header, const char* footer, bool inverted) {
  drawMessageScreen(header, pageText, pageKind, footer, inverted);
}

static void showPage() {
  display.fastmodeOff();            // full refresh: crisp, and the flash gets attention
  display.clearMemory();
  drawPageScreen(kindLabel(pageKind), "Press button to acknowledge", force::isUrgent(pageKind));
  display.update();
  screen = SCR_PAGE;
}

// Another guard answered this security call: show who, stop the reminders,
// and let one press dismiss it.
static void showHandled() {
  display.fastmodeOff();
  display.clearMemory();
  drawPageScreen("HANDLED", "Press button to dismiss", false);
  display.update();
  screen = SCR_ACKED;
}

static void showAcked() {
  display.fastmodeOff();            // full refresh so an inverted emergency clears cleanly
  display.clearMemory();
  drawPageScreen("ACKNOWLEDGED", "Thank you - on your way", false);   // normal colours once handled
  display.update();
  screen = SCR_ACKED;
}

// ---------------------------------------------------------------- FORCE frames

// ---------------------------------------------------------------- find my pager

// The parent's pager while it's being looked for: inverted, so it stands out.
static void showLocate() {
  display.fastmodeOff();
  display.clearMemory();
  drawMessageScreen("LOCATING", locateText, force::K_GENERAL, "Press button when found", true);
  display.update();
  screen = SCR_LOCATE;
}

// Back to whatever was showing before the search.
static void afterSearch() {
  if (pageActive) { if (pageAcked) showAcked(); else showPage(); }
  else showIdle();
}

static void stopLocate() {
  locateUntil = 0;
  Serial.println("# LOCATE stopped");
  afterSearch();
}

// A beacon: header only, hops 0 so repeaters never pass it on, at low power.
static void sendBeacon() {
  uint8_t buf[force::HEADER_LEN];
  force::writeHeader(buf, force::T_BEACON, myId, force::ADDR_BROADCAST, txSeq++);
  buf[force::OFF_HOPS] = 0;
  radio.setOutputPower(PF_LOCATE_POWER);
  radio.transmit(buf, sizeof(buf));
  radio.setOutputPower(PF_TX_POWER);
  startRx();
}

static void sendFound(uint16_t target) {
  uint8_t p[2];
  force::put16(p, target);
  sendFrame(force::T_FOUND, p, sizeof(p));
}

// Finder screen: a 10-bar signal meter, WARMER / COLDER, and who we're after.
static void drawFinder() {
  bool fresh = findLastBeacon && millis() - findLastBeacon < 4000;
  int bars = 0;
  if (fresh) {
    // about -115 dBm (far) to -45 dBm (in arm's reach) at the beacons' low power
    bars = (int)((findEma + 115.0f) / 7.0f + 0.5f);
    bars = bars < 1 ? 1 : (bars > 10 ? 10 : bars);
  }
  const char* trend = "NO SIGNAL";
  if (fresh && findHist[3] != 0) {
    float d = findEma - findHist[3];             // change over the last ~3 seconds
    trend = d > 3 ? "WARMER" : (d < -3 ? "COLDER" : "STEADY");
  } else if (fresh) {
    trend = "SIGNAL";
  }

  // A partial refresh each second; a full one now and then clears ghosting.
  if (++findDraws % 20 == 0) display.fastmodeOff(); else display.fastmodeOn();
  display.clearMemory();
  char hdr[20];
  snprintf(hdr, sizeof(hdr), "FIND PAGER %02u", findTarget);
  drawHeader(hdr);
  for (int i = 0; i < 10; i++) {
    int16_t h = 8 + i * 6, x = 8 + i * 13, y = 96 - h;
    if (i < bars) display.fillRect(x, y, 10, h, BLACK);
    else display.drawRect(x, y, 10, h, BLACK);
  }
  display.setTextColor(BLACK);
  display.setFont(&FreeSansBold12pt7b);
  display.setCursor(148, 52);
  display.print(trend);
  display.setFont(&FreeSansBold9pt7b);
  drawWrapped(findText[0] ? findText : "Walk until the bars rise", 148, 60, display.width() - 148 - 4, 38);
  drawFooter(fresh ? "Press button when found" : "Keep moving - no signal yet");
  display.update();
  screen = SCR_FIND;
}

static void onBeacon(int16_t rssi) {
  findEma = findLastBeacon ? findEma * 0.65f + rssi * 0.35f : (float)rssi;
  findLastBeacon = millis();
}

static void stopFind() {
  findTarget = 0;
  pageActive = false;                            // the security call is done with
  Serial.println("# FIND stopped");
  showIdle();
}

static void handleFrame(const uint8_t* buf, size_t len, int16_t rssi, int8_t snr) {
  force::Header h;
  if (!force::parseHeader(buf, len, h)) return;
  if (h.dst != myId && h.dst != force::ADDR_BROADCAST) return;
  if (h.type == force::T_BEACON) {               // the pager we're finding, heard directly
    if (findTarget && h.src == findTarget && h.hops == 0) onBeacon(rssi);
    return;
  }
  if (h.src != force::ADDR_HUB) return;          // pagers only obey the hub
  if (dups.seen(h.src, h.seq, millis())) return;  // already handled this copy
  const uint8_t* p = buf + force::HEADER_LEN;
  size_t plen = len - force::HEADER_LEN;
  bool broadcast = h.dst == force::ADDR_BROADCAST;
  lastRssi = rssi;

  switch (h.type) {
    case force::T_PAGE: {
      if (plen < 3) return;
      uint16_t msgId = force::get16(p);
      bool repeat = pageActive && msgId == pageMsgId;

      // Acknowledge first, so the hub hears back before the slow e-paper redraw.
      if (!broadcast) {
        if (repeat && pageAcked) { replyJitter(); sendAckUser(msgId); }
        else sendAckRx(msgId, rssi, snr);
      }
      if (repeat) return;                         // hub retry: already showing

      pageMsgId = msgId;
      pageKind = p[2] <= (uint8_t)force::K_LAST ? p[2] : (uint8_t)force::K_GENERAL;
      size_t tl = min(plen - 3, (size_t)force::MAX_TEXT);
      memcpy(pageText, p + 3, tl);
      pageText[tl] = '\0';
      pageActive = true;
      pageAcked = false;
      pageShownAt = lastReminder = millis();
      if (h.via == force::VIA_DIRECT)
        Serial.printf("# PAGE id=%u kind=%u \"%s\" rssi=%d snr=%d direct\n",
                      msgId, pageKind, pageText, rssi, snr);
      else
        Serial.printf("# PAGE id=%u kind=%u \"%s\" rssi=%d snr=%d via R%u\n",
                      msgId, pageKind, pageText, rssi, snr, h.via - force::REPEATER_BASE);
      alertPulse(pageKind);
      showPage();
      break;
    }
    case force::T_ASSIGN: {
      if (broadcast || plen == 0) return;
      char text[force::MAX_TEXT + 1];
      size_t tl = min(plen, (size_t)force::MAX_TEXT);
      memcpy(text, p, tl);
      text[tl] = '\0';
      scheduleStatus();
      if (strcmp(text, assignedTo) == 0) return;    // the hub's second copy: no redraw
      strcpy(assignedTo, text);
      prefs.putString("asg", assignedTo);
      Serial.printf("# ASSIGN \"%s\"\n", assignedTo);
      if (!pageActive) showIdle();
      break;
    }
    case force::T_CLEAR:
      if (!broadcast) scheduleStatus();
      if (!assignedTo[0] && !pageActive) return;    // already clear
      Serial.println("# CLEAR");
      pageActive = false;
      assignedTo[0] = '\0';
      prefs.remove("asg");
      showIdle();
      break;
    case force::T_LOCATE: {
      if (broadcast || plen < 2) return;
      uint16_t secs = force::get16(p);
      if (secs == 0) { if (locateUntil) stopLocate(); break; }
      bool already = locateUntil != 0;
      locateUntil = millis() + (uint32_t)secs * 1000;      // the hub resends to extend it
      if (already) break;
      size_t tl = plen > 2 ? min(plen - 2, (size_t)force::MAX_TEXT) : 0;
      if (tl) { memcpy(locateText, p + 2, tl); locateText[tl] = '\0'; }
      else strcpy(locateText, "We're looking for you - please see a staff member");
      Serial.printf("# LOCATE %us \"%s\"\n", secs, locateText);
      nextBeaconAt = nextLocatePulse = millis();
      showLocate();
      break;
    }
    case force::T_FIND: {
      if (broadcast || plen < 4) return;
      uint16_t target = force::get16(p), secs = force::get16(p + 2);
      if (secs == 0) { if (findTarget == target) stopFind(); break; }
      bool already = findTarget == target;
      findTarget = target;
      findUntil = millis() + (uint32_t)secs * 1000;
      if (already) break;
      size_t tl = plen > 4 ? min(plen - 4, (size_t)force::MAX_TEXT) : 0;
      memcpy(findText, p + 4, tl); findText[tl] = '\0';
      findLastBeacon = 0; findEma = 0; findDraws = 0;
      for (float& v : findHist) v = 0;
      Serial.printf("# FIND pager %u for %us\n", target, secs);
      led(true); vibe(true); delay(150); led(false); vibe(false);
      display.fastmodeOff();
      findDraws = 0;
      drawFinder();
      findNextDraw = millis() + 1000;
      break;
    }
    case force::T_CANCEL:
      if (plen >= 2 && force::get16(p) == pageMsgId && pageActive) {
        if (plen > 2) {
          // CANCEL with text: the call was handled by someone else (security).
          // Repeats of it carry the same text, so redraw only once.
          if (pageAcked) break;
          size_t tl = min(plen - 2, (size_t)force::MAX_TEXT);
          memcpy(pageText, p + 2, tl);
          pageText[tl] = '\0';
          pageAcked = true;               // no more reminders; a press dismisses
          Serial.printf("# HANDLED \"%s\"\n", pageText);
          led(true); vibe(true); delay(150); led(false); vibe(false);
          showHandled();
        } else {
          Serial.println("# CANCEL");
          pageActive = false;
          showIdle();
        }
      }
      break;
    default:
      break;
  }
}

// ---------------------------------------------------------------- buttons

static bool buttonPressed() {
  static uint32_t lastPress = 0;
  bool down = digitalRead(PF_BTN_ACK) == LOW || digitalRead(PF_BTN_BOOT) == LOW;
  if (down && millis() - lastPress > 400) {
    lastPress = millis();
    return true;
  }
  return false;
}

// ---------------------------------------------------------------- console

static void handleConsole(char* l) {
  if (strncmp(l, "id ", 3) == 0) {
    long v = atol(l + 3);
    if (v < 1 || v > 0x0EFF) { Serial.println("# id must be 1-3839"); return; }
    myId = (uint16_t)v;
    prefs.putUShort("id", myId);
    Serial.printf("# pager id set to %u\n", myId);
    if (!pageActive) showIdle();
  } else if (strncmp(l, "freq ", 5) == 0) {
    float f = atof(l + 5);
    if (!force::validFreq(f)) {
      Serial.printf("# freq must be %.2f-%.2f MHz\n", force::RF_FREQ_MIN_MHZ, force::RF_FREQ_MAX_MHZ);
      return;
    }
    if (radio.setFrequency(f) != RADIOLIB_ERR_NONE) { Serial.println("# radio rejected that frequency"); return; }
    freqMhz = f;
    prefs.putFloat("freq", f);
    startRx();
    Serial.printf("# frequency set to %.3f MHz\n", freqMhz);
  } else if (strcmp(l, "info") == 0) {
    Serial.printf("# PageForce pager fw=%u id=%u freq=%.3f batt=%umV last_rssi=%d assigned=\"%s\"\n",
                  FW_VERSION, myId, freqMhz, batteryMv(), lastRssi, assignedTo);
    // Machine-readable line for the hub's setup station
    Serial.printf("INFO role=pager board=%s fw=%u id=%u freq=%.3f batt=%u mac=%s\n",
                  PF_BOARD_NAME, FW_VERSION, myId, freqMhz, batteryMv(), pfdev::mac());
  } else if (strcmp(l, "test") == 0) {
    pageMsgId = 0xFFFE; pageKind = force::K_PAGE;
    strcpy(pageText, "Emma - Room 4 - Please come");
    pageActive = true; pageAcked = false;
    pageShownAt = lastReminder = millis();
    alertPulse(pageKind);
    showPage();
  } else if (l[0]) {
    Serial.println("# commands: id <n> | freq <MHz> | info | test");
  }
}

// ---------------------------------------------------------------- main

void setup() {
  Serial.begin(115200);
  uint32_t t0 = millis();
  while (!Serial && millis() - t0 < 2000) delay(10);

  if (PF_LED >= 0)  { pinMode(PF_LED, OUTPUT); led(false); }
  if (PF_VIBE >= 0) { pinMode(PF_VIBE, OUTPUT); vibe(false); }
  pinMode(PF_BTN_ACK, INPUT_PULLUP);
  pinMode(PF_BTN_BOOT, INPUT_PULLUP);
  pinMode(PF_VBAT_CTRL, OUTPUT);
  digitalWrite(PF_VBAT_CTRL, LOW);
  analogSetPinAttenuation(PF_VBAT_ADC, ADC_2_5db);

  prefs.begin("pageforce", false);
  myId = prefs.getUShort("id", 1);
  freqMhz = prefs.getFloat("freq", force::RF_DEFAULT_FREQ_MHZ);
  if (prefs.isKey("asg")) prefs.getString("asg", assignedTo, sizeof(assignedTo));
  if (!force::validFreq(freqMhz)) freqMhz = force::RF_DEFAULT_FREQ_MHZ;
  Serial.printf("# PageForce pager fw=%u id=%u freq=%.3f\n", FW_VERSION, myId, freqMhz);

  display.setRotation(3);           // landscape, USB on the left (as MeshCore)
  display.clear();
  // Power-on splash from the brand kit, shown while the radio starts up
  display.clearMemory();
  display.drawBitmap(0, 0, pageforce_landscape_bitmap, pageforce_landscape_width,
                     pageforce_landscape_height, BLACK);
  display.update();

  loraSpi.begin(PF_LORA_SCLK, PF_LORA_MISO, PF_LORA_MOSI, PF_LORA_NSS);
  int16_t st = force::radioBegin(radio, PF_TX_POWER, freqMhz);
  if (st != RADIOLIB_ERR_NONE) {
    display.clearMemory();
    drawHeader("ERROR");
    drawWrapped("Radio failed", 6, 26, display.width() - 12, 72);
    display.update();
    for (;;) { Serial.printf("# radio init failed: %d\n", st); delay(2000); }
  }
  radio.setPacketReceivedAction(onDio1);
  startRx();

  showIdle();
  nextStatusAt = millis() + 3000 + (esp_random() % 5000);
}

void loop() {
  // Incoming FORCE frame
  if (rxFlag) {
    rxFlag = false;
    uint8_t buf[255];
    size_t len = radio.getPacketLength();
    if (len > sizeof(buf)) len = sizeof(buf);
    int16_t st = radio.readData(buf, len);
    int16_t rssi = (int16_t)radio.getRSSI();
    int8_t snr = (int8_t)radio.getSNR();
    startRx();
    if (st == RADIOLIB_ERR_NONE) handleFrame(buf, len, rssi, snr);
  }

  // Parent (or guard) pressed the button
  bool pressed = buttonPressed();
  if (pressed && findTarget) {                   // guard: found them
    uint16_t t = findTarget;
    sendFound(t);
    Serial.printf("# FOUND pager %u\n", t);
    stopFind();
    pressed = false;
  }
  if (pressed && locateUntil) {                  // parent: they've seen the screen
    if (pageActive && !pageAcked) {
      pageAcked = true;
      if (pageMsgId != 0xFFFE) sendAckUser(pageMsgId);
    }
    replyJitter();
    sendFound(myId);
    Serial.println("# FOUND (this pager)");
    stopLocate();
    pressed = false;
  }
  if (pressed) {
    if (pageActive && !pageAcked) {
      pageAcked = true;
      if (pageMsgId != 0xFFFE) sendAckUser(pageMsgId);
      Serial.printf("# ACK_USER id=%u\n", pageMsgId);
      led(true); delay(100); led(false);
      showAcked();
    } else if (pageActive && pageAcked) {
      pageActive = false;           // second press dismisses
      showIdle();
    }
  }

  // Being looked for: beacon about once a second, buzz every 5 s
  if (locateUntil) {
    uint32_t now = millis();
    if ((int32_t)(now - locateUntil) >= 0) stopLocate();
    else {
      if ((int32_t)(now - nextBeaconAt) >= 0) { sendBeacon(); nextBeaconAt = now + 900 + (esp_random() % 200); }
      if ((int32_t)(now - nextLocatePulse) >= 0) {
        for (int i = 0; i < 2; i++) { led(true); vibe(true); delay(200); led(false); vibe(false); delay(150); }
        nextLocatePulse = millis() + 5000;
      }
    }
  }

  // Finding a pager: redraw the meter about once a second
  if (findTarget) {
    uint32_t now = millis();
    if ((int32_t)(now - findUntil) >= 0) stopFind();
    else if ((int32_t)(now - findNextDraw) >= 0) {
      findHist[3] = findHist[2]; findHist[2] = findHist[1]; findHist[1] = findHist[0];
      findHist[0] = (findLastBeacon && now - findLastBeacon < 4000) ? findEma : 0;
      drawFinder();
      findNextDraw = millis() + 1000;
    }
  }

  // Remind until acknowledged (a search has its own buzz)
  if (pageActive && !pageAcked && !locateUntil && !findTarget && millis() - lastReminder > REMINDER_MS) {
    lastReminder = millis();
    alertPulse(pageKind);
  }

  // Periodic status check-in
  if ((int32_t)(millis() - nextStatusAt) >= 0) {
    sendStatus();
    nextStatusAt = millis() + STATUS_PERIOD_MS + (esp_random() % 10000);
  }
  if (statusDueAt && (int32_t)(millis() - statusDueAt) >= 0) {
    statusDueAt = 0;
    sendStatus();
  }

  // Serial console
  static char line[64];
  static size_t n = 0;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') { line[n] = '\0'; if (n) handleConsole(line); n = 0; }
    else if (n < sizeof(line) - 1) line[n++] = c;
  }
}
