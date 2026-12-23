// FORCE radio profile: LoRa PHY settings and SX1262 setup shared by every node.
//
// 500 kHz bandwidth on a single channel. Under FCC Part 15.247 a fixed
// channel needs >= 500 kHz bandwidth (narrower channels must hop), and it
// keeps airtime short: a 40-byte frame at SF9/500k is ~50 ms.
//
// Frequency: default 917.5 MHz (occupies 917.25-917.75), chosen to stay
// clear of the US defaults of other systems sharing 902-928 MHz:
//   LoRaWAN US915     uplinks 902.3-914.9, downlinks 923.3-927.5
//   Meshtastic        LongFast 906.875, MediumFast 913.125, MediumSlow 914.875,
//                     ShortFast 918.875, ShortSlow 920.625 (others lower/higher)
//   MeshCore          910.525 (USA/Canada recommended)
//   Z-Wave            908.42, 916.0;  Z-Wave LR 912.0, 920.0
// Every node stores its own frequency (serial command `freq <MHz>`), so a
// site with local interference can move. All nodes on a site must match.
// SF, bandwidth, coding rate and sync word are fixed for FORCE v1.

#pragma once
#include <Arduino.h>
#include <SPI.h>
#include <RadioLib.h>

namespace force {

#ifndef FORCE_DEFAULT_FREQ_MHZ
#define FORCE_DEFAULT_FREQ_MHZ 917.5f
#endif

static const float   RF_DEFAULT_FREQ_MHZ = FORCE_DEFAULT_FREQ_MHZ;
static const float   RF_BW_KHZ    = 500.0f;
static const uint8_t RF_SF        = 9;
static const uint8_t RF_CR        = 5;      // 4/5
static const uint8_t RF_SYNC_WORD = 0x12;   // private network
static const uint16_t RF_PREAMBLE = 16;
static const float   RF_TCXO_V    = 1.8f;

// A 500 kHz channel must sit entirely inside 902-928 MHz.
static const float RF_FREQ_MIN_MHZ = 902.25f;
static const float RF_FREQ_MAX_MHZ = 927.75f;
inline bool validFreq(float mhz) { return mhz >= RF_FREQ_MIN_MHZ && mhz <= RF_FREQ_MAX_MHZ; }

// Bring the SX1262 up with our settings. Returns a RadioLib status code
// (RADIOLIB_ERR_NONE on success) and prints what failed to Serial.
inline int16_t radioBegin(SX1262& radio, int8_t txPower, float freqMhz) {
  if (!validFreq(freqMhz)) freqMhz = RF_DEFAULT_FREQ_MHZ;
  int16_t st = radio.begin(freqMhz, RF_BW_KHZ, RF_SF, RF_CR,
                           RF_SYNC_WORD, txPower, RF_PREAMBLE, RF_TCXO_V,
                           false /* DC-DC regulator, not LDO */);
  if (st != RADIOLIB_ERR_NONE) {
    Serial.printf("# radio.begin failed: %d\n", st);
    return st;
  }
  // All the Heltec boards drive the antenna switch from DIO2.
  if ((st = radio.setDio2AsRfSwitch(true)) != RADIOLIB_ERR_NONE) return st;
  if ((st = radio.setCurrentLimit(140)) != RADIOLIB_ERR_NONE)   return st;
  if ((st = radio.setRxBoostedGainMode(true)) != RADIOLIB_ERR_NONE) return st;
  if ((st = radio.setCRC(2)) != RADIOLIB_ERR_NONE)              return st;
  return RADIOLIB_ERR_NONE;
}

}  // namespace force
