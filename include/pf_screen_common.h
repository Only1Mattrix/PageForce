// Pieces shared by the hub modem's and the repeaters' OLED screens.
#pragma once
#include "pf_oled.h"
#include "pf_oled_art.h"

namespace pfscreen {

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

// Battery outline at (x, y), 18x9, filled to `pct`; "USB" when there's no battery.
inline void battery(int xRight, int y, int mv) {
  if (mv < 2500) {                       // no battery fitted: running from USB
    textRight(FONT_SMALL, xRight, y - 2, "USB");
    return;
  }
  int pct = (mv - 3300) * 100 / (4150 - 3300);
  if (pct < 0) pct = 0;
  if (pct > 100) pct = 100;
  int x = xRight - 20;
  frame(x, y, 18, 9);
  fill(x + 18, y + 2, 2, 5);
  fill(x + 2, y + 2, (14 * pct + 50) / 100, 5);
}

// Five signal bars, bottom-aligned at yBottom; how many lit depends on RSSI.
inline int signalBars(int rssi) {
  if (rssi >= -70) return 5;
  if (rssi >= -85) return 4;
  if (rssi >= -100) return 3;
  if (rssi >= -110) return 2;
  if (rssi >= -118) return 1;
  return 0;
}

inline void bars(int x, int yBottom, int n) {
  for (int i = 0; i < 5; i++) {
    int h = 4 + i * 3;
    if (i < n) fill(x + i * 6, yBottom - h, 4, h);
    else frame(x + i * 6, yBottom - h, 4, h);
  }
}

}  // namespace pfscreen
