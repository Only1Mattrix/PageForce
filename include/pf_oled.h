// Minimal SSD1306 128x64 driver for the Heltec WiFi LoRa 32 V4's OLED.
// Framebuffer + bitmaps + proportional bitmap fonts (pf_oled_art.h).
//
// V4 wiring: SDA 17, SCL 18, reset 21, and the display is powered from Vext
// (LOW = on): GPIO36 on the V4, GPIO40 on the V4-R8 (Heltec wiki). Address 0x3C.
// Works with the SSD1306 and the SSD1315 fitted to V4.3 boards.

#pragma once
#include <Arduino.h>
#include <Wire.h>

namespace pfoled {

struct Font {
  uint8_t height;
  const uint8_t* widths;     // 95 entries, ASCII 32..126
  const uint16_t* offsets;
  const uint8_t* bits;       // row-major, MSB first, (w+7)/8 bytes per row
};

static const int W = 128, H = 64;
static uint8_t fb[W * H / 8];          // SSD1306 page layout: byte = 8 vertical pixels
static bool present = false;
static int ox = 0, oy = 0;             // whole-screen shift, against burn-in

#ifndef PF_OLED_SDA
#define PF_OLED_SDA 17
#define PF_OLED_SCL 18
#define PF_OLED_RST 21
#endif
#ifndef PF_OLED_VEXT
#error "Set PF_OLED_VEXT (Vext power control: GPIO36 on the V4, GPIO40 on the V4-R8)"
#endif
static const uint8_t ADDR = 0x3C;

inline void cmd(uint8_t c) {
  Wire.beginTransmission(ADDR);
  Wire.write(0x00);
  Wire.write(c);
  Wire.endTransmission();
}

inline bool begin() {
  pinMode(PF_OLED_VEXT, OUTPUT);
  digitalWrite(PF_OLED_VEXT, LOW);     // power the display
  delay(30);
  pinMode(PF_OLED_RST, OUTPUT);
  digitalWrite(PF_OLED_RST, LOW);
  delay(20);
  digitalWrite(PF_OLED_RST, HIGH);
  delay(20);
  Wire.begin(PF_OLED_SDA, PF_OLED_SCL, 700000);
  Wire.beginTransmission(ADDR);
  present = Wire.endTransmission() == 0;
  if (!present) return false;
  static const uint8_t init[] = {
    0xAE,             // display off
    0xD5, 0x80,       // clock
    0xA8, 0x3F,       // multiplex 64
    0xD3, 0x00,       // offset
    0x40,             // start line 0
    0x8D, 0x14,       // charge pump on
    0x20, 0x00,       // horizontal addressing
    0xA1, 0xC8,       // segment remap + COM scan reversed (pins at the top edge)
    0xDA, 0x12,       // COM pins
    0x81, 0xCF,       // contrast
    0xD9, 0xF1,       // precharge
    0xDB, 0x40,       // VCOM detect
    0xA4, 0xA6,       // follow RAM, not inverted
    0xAF,             // display on
  };
  for (uint8_t c : init) cmd(c);
  return true;
}

inline void contrast(uint8_t v) { if (present) { cmd(0x81); cmd(v); } }

// Panel on/off (the framebuffer is kept); off draws almost nothing.
inline void power(bool on) { if (present) cmd(on ? 0xAF : 0xAE); }

inline void clear() { memset(fb, 0, sizeof(fb)); }

inline void pixel(int x, int y, bool on = true) {
  x += ox; y += oy;
  if (x < 0 || y < 0 || x >= W || y >= H) return;
  uint8_t& b = fb[x + (y >> 3) * W];
  if (on) b |= 1 << (y & 7); else b &= ~(1 << (y & 7));
}

inline void fill(int x, int y, int w, int h, bool on = true) {
  for (int j = 0; j < h; j++)
    for (int i = 0; i < w; i++) pixel(x + i, y + j, on);
}

inline void hline(int x, int y, int w, bool on = true) { fill(x, y, w, 1, on); }

inline void frame(int x, int y, int w, int h) {
  hline(x, y, w); hline(x, y + h - 1, w);
  fill(x, y, 1, h); fill(x + w - 1, y, 1, h);
}

// Draw a 1-bit bitmap; `on` false draws it dark (for use on a filled box).
inline void bitmap(int x, int y, const uint8_t* bits, int w, int h, bool on = true) {
  int stride = (w + 7) / 8;
  for (int j = 0; j < h; j++)
    for (int i = 0; i < w; i++)
      if (pgm_read_byte(bits + j * stride + i / 8) & (0x80 >> (i & 7))) pixel(x + i, y + j, on);
}

inline int textWidth(const Font& f, const char* s) {
  int w = 0;
  for (; *s; s++) {
    uint8_t c = (uint8_t)*s;
    if (c < 32 || c > 126) c = '?';
    w += pgm_read_byte(f.widths + c - 32);
  }
  return w;
}

inline int text(const Font& f, int x, int y, const char* s, bool on = true) {
  for (; *s; s++) {
    uint8_t c = (uint8_t)*s;
    if (c < 32 || c > 126) c = '?';
    int w = pgm_read_byte(f.widths + c - 32);
    bitmap(x, y, f.bits + pgm_read_word(f.offsets + c - 32), w, f.height, on);
    x += w;
  }
  return x;
}

inline void textCenter(const Font& f, int y, const char* s, bool on = true) {
  text(f, (W - textWidth(f, s)) / 2, y, s, on);
}

inline void textRight(const Font& f, int xRight, int y, const char* s, bool on = true) {
  text(f, xRight - textWidth(f, s), y, s, on);
}

// Push the framebuffer (about 15 ms at 700 kHz).
inline void show() {
  if (!present) return;
  cmd(0x21); cmd(0); cmd(W - 1);
  cmd(0x22); cmd(0); cmd(H / 8 - 1);
  for (size_t i = 0; i < sizeof(fb); i += 64) {    // Wire's buffer is 128 bytes incl. the control byte
    Wire.beginTransmission(ADDR);
    Wire.write(0x40);
    Wire.write(fb + i, 64);
    Wire.endTransmission();
  }
}

}  // namespace pfoled
