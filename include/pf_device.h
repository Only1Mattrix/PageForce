// Small device helpers shared by all PageForce firmware.
#pragma once
#include <Arduino.h>
#include <esp_mac.h>

namespace pfdev {

// Factory MAC as "aa:bb:cc:dd:ee:ff", the same form esptool prints, so the
// hub's device registry can match a board whether it's running our firmware
// or sitting in download mode.
inline const char* mac() {
  static char buf[18] = "";
  if (!buf[0]) {
    uint8_t m[6] = {0};
    esp_efuse_mac_get_default(m);
    snprintf(buf, sizeof(buf), "%02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
  }
  return buf;
}

}  // namespace pfdev
