// What a repeater's OLED shows. Made for placing repeaters: walk it around and
// watch the hub's signal.
//
//   Boot     PageForce logo, "Repeater R3"
//   Running  repeater number and battery; the hub's signal (bars + dBm, from
//            the hub's air beacon and anything else it sends); RX / TX
//            counters that light up as frames are heard and relayed; pagers
//            heard in the last 15 minutes
//   Error    the radio didn't start
//
// The screen turns itself off after a while to save the battery (and the
// OLED); the PRG button turns it back on.

#pragma once
#include "pf_screen_common.h"

namespace pfrep {

using namespace pfoled;
using namespace pfart;

enum Mode : uint8_t { BOOT, RUN, ERROR };

struct State {
  Mode mode = BOOT;
  uint8_t num = 1;
  float freq = 0;
  unsigned fw = 0;
  int battMv = 0;
  int16_t hubRssi = 0;
  uint32_t hubAt = 0;                 // millis() the hub was last heard directly; 0 = never
  uint32_t rx = 0, tx = 0;            // frames heard / relayed
  uint32_t lastRx = 0, lastTx = 0;
  int pagers = 0;
  int16_t error = 0;
};

static const uint32_t HUB_STALE_MS = 90000;   // hub beacons every 30 s: three missed = lost

inline void ago(char* buf, size_t n, uint32_t ms) {
  uint32_t s = ms / 1000;
  if (s < 60) snprintf(buf, n, "%lus", (unsigned long)s);
  else if (s < 3600) snprintf(buf, n, "%lum", (unsigned long)(s / 60));
  else snprintf(buf, n, "%luh", (unsigned long)(s / 3600));
}

inline void draw(const State& s, uint32_t now) {
  clear();
  char buf[40];
  switch (s.mode) {
    case BOOT:
      bitmap((W - LOGO_W) / 2, 10, LOGO, LOGO_W, LOGO_H);
      snprintf(buf, sizeof(buf), "Repeater R%u", s.num);
      textCenter(FONT_SMALL, 44, buf);
      break;

    case RUN: {
      bitmap(0, 1, SYMBOL, SYMBOL_W, SYMBOL_H);
      snprintf(buf, sizeof(buf), "Repeater R%u", s.num);
      text(FONT_SMALL, SYMBOL_W + 4, 0, buf);
      pfscreen::battery(W, 2, s.battMv);
      hline(0, 15, W);

      bool heard = s.hubAt != 0;
      bool fresh = heard && now - s.hubAt < HUB_STALE_MS;
      pfscreen::bars(0, 35, fresh ? pfscreen::signalBars(s.hubRssi) : 0);
      if (!heard) {
        text(FONT_BIG, 34, 16, "No hub yet");
      } else {
        snprintf(buf, sizeof(buf), "%d dBm", s.hubRssi);
        int x = text(FONT_BIG, 34, 16, buf);
        if (!fresh || now - s.hubAt > 45000) {      // say how old the reading is
          char a[12];
          ago(a, sizeof(a), now - s.hubAt);
          textRight(FONT_SMALL, W, 20, a);
        }
        (void)x;
      }

      pfscreen::drawCounter(0, now - s.lastRx < pfscreen::FLASH_MS && s.rx, ICON_DOWN, "RX", s.rx);
      pfscreen::drawCounter(W - 62, now - s.lastTx < pfscreen::FLASH_MS && s.tx, ICON_UP, "TX", s.tx);
      pfscreen::freqText(buf, sizeof(buf), s.freq);
      text(FONT_SMALL, 0, 52, buf);
      snprintf(buf, sizeof(buf), "%d pager%s", s.pagers, s.pagers == 1 ? "" : "s");
      textRight(FONT_SMALL, W, 52, buf);
      break;
    }

    case ERROR:
      bitmap((W - LOGO_SMALL_W) / 2, 2, LOGO_SMALL, LOGO_SMALL_W, LOGO_SMALL_H);
      textCenter(FONT_BIG, 24, "Radio error");
      snprintf(buf, sizeof(buf), "R%u  -  code %d", s.num, s.error);
      textCenter(FONT_SMALL, 47, buf);
      break;
  }
}

}  // namespace pfrep
