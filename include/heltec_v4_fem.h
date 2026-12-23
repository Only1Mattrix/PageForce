// Heltec WiFi LoRa 32 V4 RF front end (external PA + LNA).
//
// Two chips have shipped: GC1109 (V4.2) and KCT8103L (V4.3, V4-R8). Both
// share the enable line on PF_FEM_CSD (GPIO2); its default pull level tells
// them apart. Logic follows MeshCore's variants/heltec_v4/LoRaFEMControl.cpp
// (MIT, see NOTICE.md).
//
// Call femInit() before the radio, femTx() before each transmit and femRx()
// after it. Used by the hub modem and repeater builds.

#pragma once
#include <Arduino.h>
#include <driver/rtc_io.h>

namespace v4fem {

enum Type { GC1109, KCT8103L };
static Type type = KCT8103L;

inline void init() {
  pinMode(PF_FEM_POWER, OUTPUT);
  digitalWrite(PF_FEM_POWER, HIGH);
  rtc_gpio_hold_dis((gpio_num_t)PF_FEM_POWER);
  delay(2);

#ifdef PF_FEM_KCT_ONLY
  type = KCT8103L;
#else
  rtc_gpio_hold_dis((gpio_num_t)PF_FEM_CSD);
  pinMode(PF_FEM_CSD, INPUT);
  delay(1);
  type = digitalRead(PF_FEM_CSD) == HIGH ? KCT8103L : GC1109;
#endif

  pinMode(PF_FEM_CSD, OUTPUT);
  digitalWrite(PF_FEM_CSD, HIGH);
  if (type == KCT8103L) {
    pinMode(PF_FEM_KCT_CTX, OUTPUT);
    digitalWrite(PF_FEM_KCT_CTX, LOW);      // RX with LNA on
  }
#ifdef PF_FEM_GC1109_TX
  else {
    pinMode(PF_FEM_GC1109_TX, OUTPUT);
    digitalWrite(PF_FEM_GC1109_TX, LOW);    // RX
  }
#endif
  Serial.printf("# FEM: %s\n", type == KCT8103L ? "KCT8103L" : "GC1109");
}

inline void tx() {
  if (type == KCT8103L) digitalWrite(PF_FEM_KCT_CTX, HIGH);
#ifdef PF_FEM_GC1109_TX
  else digitalWrite(PF_FEM_GC1109_TX, HIGH);
#endif
}

inline void rx() {
  if (type == KCT8103L) digitalWrite(PF_FEM_KCT_CTX, LOW);
#ifdef PF_FEM_GC1109_TX
  else digitalWrite(PF_FEM_GC1109_TX, LOW);
#endif
}

}  // namespace v4fem
