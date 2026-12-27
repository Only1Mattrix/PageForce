// What the hub modem's OLED shows. Kept apart from the radio code so it can be
// previewed on a PC (scripts check it by rendering the framebuffer).
//
//   Boot       PageForce logo, "Hub radio"
//   Waiting    logo, "Waiting for the hub..." (no hub software talking to it)
//   Connected  "Hub connected", TX / RX counters that light up as frames go
//              out and come in, frequency and pagers online
//   Error      the radio didn't start

#pragma once
#include "pf_oled.h"
#include "pf_oled_art.h"

namespace pfscreen {

enum Mode : uint8_t { BOOT, WAITING, CONNECTED, ERROR };

struct State {
  Mode mode = BOOT;
  float freq = 0;
  unsigned fw = 0;
  int pagers = -1;              // from the hub's heartbeat; -1 = not known
  int openPages = -1;
  uint32_t tx = 0, rx = 0;
  uint32_t lastTx = 0, lastRx = 0;   // millis() of the last frame each way
  int16_t error = 0;
};

static const uint32_t FLASH_MS = 160;   // how long TX / RX stay lit after a frame

using namespace pfoled;
using namespace pfart;

inline void drawCounter(int x, bool lit, const uint8_t* icon, const char* label, uint32_t n) {
  const int w = 62, y = 39, h = 13;
  if (lit) fill(x, y, w, h);
  else frame(x, y, w, h);
  bitmap(x + 4, y + 2, icon, ICON_UP_W, ICON_UP_H, !lit);
  char buf[16];
  if (n < 10000) snprintf(buf, sizeof(buf), "%s %lu", label, (unsigned long)n);
  else if (n < 1000000) snprintf(buf, sizeof(buf), "%s %luk", label, (unsigned long)(n / 1000));
  else snprintf(buf, sizeof(buf), "%s %luM", label, (unsigned long)(n / 1000000));
  text(FONT_SMALL, x + 17, y, buf, !lit);
}

// 917.500 -> "917.5 MHz", 915.125 -> "915.125 MHz"
inline void freqText(char* buf, size_t n, float f) {
  snprintf(buf, n, "%.3f", f);
  char* e = buf + strlen(buf) - 1;
  while (*e == '0') *e-- = '\0';
  if (*e == '.') *e = '\0';
  strncat(buf, " MHz", n - strlen(buf) - 1);
}

inline void draw(const State& s, uint32_t now) {
  clear();
  char buf[40];
  switch (s.mode) {
    case BOOT:
      bitmap((W - LOGO_W) / 2, 12, LOGO, LOGO_W, LOGO_H);
      textCenter(FONT_SMALL, 46, "Hub radio");
      break;

    case WAITING: {
      bitmap((W - LOGO_W) / 2, 4, LOGO, LOGO_W, LOGO_H);
      const char* msg = "Waiting for the hub";
      int x = (W - textWidth(FONT_SMALL, msg) - 12) / 2;
      x = text(FONT_SMALL, x, 36, msg);
      int dots = (now / 500) % 4;            // animated, so it's clearly running
      for (int i = 0; i < dots; i++) fill(x + 1 + i * 4, 45, 2, 2);
      freqText(buf, sizeof(buf), s.freq);
      snprintf(buf + strlen(buf), sizeof(buf) - strlen(buf), "  -  fw %u", s.fw);
      textCenter(FONT_SMALL, 51, buf);
      break;
    }

    case CONNECTED: {
      bitmap(0, 1, SYMBOL, SYMBOL_W, SYMBOL_H);
      text(FONT_SMALL, SYMBOL_W + 4, 0, "PageForce");
      bitmap(W - ICON_LINK_W, 0, ICON_LINK, ICON_LINK_W, ICON_LINK_H);
      hline(0, 15, W);
      textCenter(FONT_BIG, 17, "Hub connected");
      drawCounter(0, now - s.lastTx < FLASH_MS && s.tx, ICON_UP, "TX", s.tx);
      drawCounter(W - 62, now - s.lastRx < FLASH_MS && s.rx, ICON_DOWN, "RX", s.rx);
      freqText(buf, sizeof(buf), s.freq);
      text(FONT_SMALL, 0, 52, buf);
      if (s.pagers >= 0) {
        snprintf(buf, sizeof(buf), "%d pager%s", s.pagers, s.pagers == 1 ? "" : "s");
        textRight(FONT_SMALL, W, 52, buf);
      }
      break;
    }

    case ERROR:
      bitmap((W - LOGO_SMALL_W) / 2, 2, LOGO_SMALL, LOGO_SMALL_W, LOGO_SMALL_H);
      textCenter(FONT_BIG, 24, "Radio error");
      snprintf(buf, sizeof(buf), "Code %d", s.error);
      textCenter(FONT_SMALL, 47, buf);
      break;
  }
}

}  // namespace pfscreen
