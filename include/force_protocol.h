// FORCE protocol, v1: the PageForce paging protocol, carried over raw LoRa.
//
// Every FORCE frame is a 13-byte header followed by a type-specific
// payload. Multi-byte fields are little-endian. hub/force_proto.py mirrors
// this file; keep the two in step.
//
// Relaying ("managed flooding"): only fixed repeaters relay. A repeater
// rebroadcasts a frame it hasn't seen before if hops > 0, after decrementing
// hops and setting `via` to its own address. (src, seq) identifies a frame
// for duplicate detection, so every sender must bump seq for every frame,
// including retries.
//
// NOTE: FORCE v1 is plaintext. Authentication (AES-CMAC tag + replay
// counter) is planned for v2 before anything leaves the bench.
#pragma once
#include <stdint.h>
#include <string.h>

namespace force {

static const uint8_t  PROTO_VERSION = 1;
static const uint16_t NET_ID        = 0x4643;   // "FC" (FORCE). Per-site in later versions.

static const uint16_t ADDR_HUB       = 0x0000;
static const uint16_t ADDR_BROADCAST = 0xFFFF;
static const uint16_t VIA_DIRECT     = 0xFFFF;  // `via` value for a frame no repeater has touched
// Address plan:
//   0x0000          hub
//   0x0001-0x0EFF   pagers (number printed on the case)
//   0x0F00-0x0FFF   repeaters (shown as R1, R2... = 0x0F01, 0x0F02...)
static const uint16_t REPEATER_BASE  = 0x0F00;
inline bool isRepeater(uint16_t a) { return a >= 0x0F00 && a <= 0x0FFF; }
inline bool isPager(uint16_t a)    { return a >= 0x0001 && a <= 0x0EFF; }

static const uint8_t MAX_PACKET   = 96;
static const uint8_t MAX_TEXT     = 80;
static const uint8_t DEFAULT_HOPS = 3;          // up to 3 repeaters in a chain

enum MsgType : uint8_t {
  T_PAGE      = 0x01,  // hub -> pager   : msg_id(2) kind(1) text(n)
  T_ACK_RX    = 0x02,  // pager -> hub   : msg_id(2) rssi(i16) snr(i8)
  T_ACK_USER  = 0x03,  // pager -> hub   : msg_id(2)
  T_STATUS    = 0x04,  // node -> hub    : batt_mv(2) uptime_s(4) last_rssi(i16) fw(1)
                       //                  then pagers: flags(1)   repeaters: relayed(4)
  T_ASSIGN    = 0x05,  // hub -> pager   : text(n)  e.g. "Smith family"
  T_CLEAR     = 0x06,  // hub -> pager   : (none)   back to idle screen
  T_CANCEL    = 0x07,  // hub -> pager   : msg_id(2) [text]; with text the pager shows
                       //                  "HANDLED" + text (someone else answered it)
  // Find my pager (fw 6+)
  T_LOCATE    = 0x08,  // hub -> pager   : secs(2) [text]  beacon + "we're looking for you"
                       //                  for secs; secs 0 stops
  T_BEACON    = 0x09,  // pager -> all   : (none) sent with hops 0 at low power, so only
                       //                  pagers in direct range hear it; never relayed
  T_FIND      = 0x0A,  // hub -> pager   : target(2) secs(2) [text]  show the hotter/colder
                       //                  finder for target's beacons; secs 0 stops
  T_FOUND     = 0x0B,  // pager -> hub   : target(2)  search over (target's or finder's button)
};

// Message kinds, matching the teacher app's actions. EMERGENCY and
// SECURITY_EMERGENCY are urgent (inverted screen, stronger alert pattern).
// STATUS flags byte (pagers)
static const uint8_t SF_ASSIGNED = 0x01;   // showing a family, not the QR

enum Kind : uint8_t {
  K_PAGE      = 0,   // Page Parent: routine request to return to the classroom
  K_EMERGENCY = 1,   // Emergency Page: urgent, needs immediate attention
  K_CLOTHES   = 2,   // Needs Clothes: change of clothing needed
  K_GENERAL   = 3,   // General Message: other non-urgent communication
  K_SECURITY  = 4,   // Call Security: sent to every security staff pager
  K_SECURITY_EMERGENCY = 5,  // Security Emergency: urgent, to every security pager
  K_LAST      = K_SECURITY_EMERGENCY,
};
inline bool isUrgent(uint8_t kind) { return kind == K_EMERGENCY || kind == K_SECURITY_EMERGENCY; }

#pragma pack(push, 1)
struct Header {
  uint8_t  version;
  uint16_t net_id;
  uint8_t  type;
  uint16_t src;     // original sender; repeaters never change it
  uint16_t dst;
  uint16_t seq;     // per-sender counter, new value for every frame sent
  uint8_t  hops;    // relays remaining
  uint16_t via;     // last repeater to relay this frame, or VIA_DIRECT
};
#pragma pack(pop)

static const uint8_t HEADER_LEN = sizeof(Header);
static_assert(sizeof(Header) == 13, "header must be 13 bytes");
static const uint8_t OFF_HOPS = 10;   // byte offsets, for repeaters patching in place
static const uint8_t OFF_VIA  = 11;

inline void     put16(uint8_t* p, uint16_t v) { p[0] = v & 0xFF; p[1] = v >> 8; }
inline uint16_t get16(const uint8_t* p)       { return p[0] | (uint16_t(p[1]) << 8); }
inline void     put32(uint8_t* p, uint32_t v) { for (int i = 0; i < 4; i++) p[i] = (v >> (8 * i)) & 0xFF; }

// Returns true if buf holds a v1 frame for our network.
inline bool parseHeader(const uint8_t* buf, size_t len, Header& h) {
  if (len < HEADER_LEN) return false;
  memcpy(&h, buf, HEADER_LEN);
  return h.version == PROTO_VERSION && h.net_id == NET_ID;
}

inline size_t writeHeader(uint8_t* buf, uint8_t type, uint16_t src, uint16_t dst, uint16_t seq) {
  Header h{PROTO_VERSION, NET_ID, type, src, dst, seq, DEFAULT_HOPS, VIA_DIRECT};
  memcpy(buf, &h, HEADER_LEN);
  return HEADER_LEN;
}

// Remembers recently seen (src, seq) pairs so each frame is handled once,
// however many repeaters deliver a copy. Entries expire after `ttlMs`.
template <int N = 48>
struct DupCache {
  struct Entry { uint16_t src, seq; uint32_t at; };
  Entry e[N] = {};
  int next = 0;

  // Returns true if the frame was already seen; otherwise records it.
  bool seen(uint16_t src, uint16_t seq, uint32_t now, uint32_t ttlMs = 30000) {
    for (int i = 0; i < N; i++)
      if (e[i].at && e[i].src == src && e[i].seq == seq && now - e[i].at < ttlMs) return true;
    e[next] = {src, seq, now ? now : 1};
    next = (next + 1) % N;
    return false;
  }
};

}  // namespace force
