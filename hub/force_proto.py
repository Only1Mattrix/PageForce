"""FORCE protocol v1: Python mirror of include/force_protocol.h and force_radio.h.

Keep the constants and layouts here in step with the C header.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

PROTO_VERSION = 1
NET_ID = 0x4643            # "FC"

ADDR_HUB = 0x0000
ADDR_BROADCAST = 0xFFFF
VIA_DIRECT = 0xFFFF
REPEATER_BASE = 0x0F00

# Default FORCE frequency; see include/force_radio.h for why 917.5 MHz.
DEFAULT_FREQ_MHZ = 917.5
FREQ_MIN_MHZ = 902.25
FREQ_MAX_MHZ = 927.75


def is_repeater(addr: int) -> bool:
    return 0x0F00 <= addr <= 0x0FFF


def is_pager(addr: int) -> bool:
    return 0x0001 <= addr <= 0x0EFF


def node_name(addr: int) -> str:
    """'hub', 'pager 7', 'R1' ..."""
    if addr == ADDR_HUB:
        return "hub"
    if is_repeater(addr):
        return f"R{addr - REPEATER_BASE}"
    return f"pager {addr}"

MAX_PACKET = 96
MAX_TEXT = 80
DEFAULT_HOPS = 3

T_PAGE = 0x01
T_ACK_RX = 0x02
T_ACK_USER = 0x03
T_STATUS = 0x04
T_ASSIGN = 0x05
T_CLEAR = 0x06
T_CANCEL = 0x07
# Find my pager (pager fw 6+)
T_LOCATE = 0x08    # hub -> pager: secs(2) [text]: beacon and show "we're looking for you"
T_BEACON = 0x09    # pager -> all: hops 0, low power, never relayed
T_FIND = 0x0A      # hub -> pager: target(2) secs(2) [text]: hotter/colder finder
T_FOUND = 0x0B     # pager -> hub: target(2): the search is over

SF_ASSIGNED = 0x01        # STATUS flags (pagers): showing a family, not the QR

TYPE_NAMES = {
    T_PAGE: "PAGE", T_ACK_RX: "ACK_RX", T_ACK_USER: "ACK_USER",
    T_STATUS: "STATUS", T_ASSIGN: "ASSIGN", T_CLEAR: "CLEAR", T_CANCEL: "CANCEL",
    T_LOCATE: "LOCATE", T_BEACON: "BEACON", T_FIND: "FIND", T_FOUND: "FOUND",
}

# Message kinds (PAGE payload byte 2), matching the teacher app's actions.
KIND_PAGE = 0          # Page Parent
KIND_EMERGENCY = 1     # Emergency Page (urgent)
KIND_CLOTHES = 2       # Needs Clothes
KIND_GENERAL = 3       # General Message
KIND_SECURITY = 4      # Call Security (to every security staff pager)
KIND_SECURITY_EMERGENCY = 5   # Security Emergency (urgent, every security pager)
KINDS = {"page": KIND_PAGE, "emergency": KIND_EMERGENCY, "clothes": KIND_CLOTHES, "general": KIND_GENERAL,
         "security": KIND_SECURITY, "security_emergency": KIND_SECURITY_EMERGENCY}
KIND_NAMES = {v: k for k, v in KINDS.items()}
SECURITY_KINDS = (KIND_SECURITY, KIND_SECURITY_EMERGENCY)


def is_urgent(kind: int) -> bool:
    """Urgent kinds get the inverted screen and the stronger alert on the pager."""
    return kind in (KIND_EMERGENCY, KIND_SECURITY_EMERGENCY)

# Older names, kept so console commands read naturally
P_NORMAL = KIND_PAGE
P_URGENT = KIND_EMERGENCY

_HDR = struct.Struct("<BHBHHHBH")  # version net_id type src dst seq hops via
HEADER_LEN = _HDR.size
assert HEADER_LEN == 13


@dataclass
class Frame:
    type: int
    src: int
    dst: int
    seq: int
    hops: int
    via: int
    payload: bytes

    @property
    def relayed(self) -> bool:
        return self.via != VIA_DIRECT

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type, f"0x{self.type:02X}")


def encode(type_: int, src: int, dst: int, seq: int, payload: bytes = b"", hops: int = DEFAULT_HOPS) -> bytes:
    buf = _HDR.pack(PROTO_VERSION, NET_ID, type_, src, dst, seq & 0xFFFF, hops, VIA_DIRECT) + payload
    if len(buf) > MAX_PACKET:
        raise ValueError(f"frame too long ({len(buf)} > {MAX_PACKET} bytes)")
    return buf


def decode(buf: bytes) -> Frame | None:
    """Returns a Frame for a FORCE v1 frame on our network, else None."""
    if len(buf) < HEADER_LEN:
        return None
    ver, net, type_, src, dst, seq, hops, via = _HDR.unpack_from(buf)
    if ver != PROTO_VERSION or net != NET_ID:
        return None
    return Frame(type_, src, dst, seq, hops, via, bytes(buf[HEADER_LEN:]))


def _text(s: str) -> bytes:
    # The pager's fonts are ASCII only; replace anything else.
    b = s.encode("ascii", "replace")
    return b[:MAX_TEXT]


# ---- payload builders (hub -> pager)

def page_payload(msg_id: int, text: str, kind: int = KIND_PAGE) -> bytes:
    return struct.pack("<HB", msg_id & 0xFFFF, kind) + _text(text)


def assign_payload(text: str) -> bytes:
    return _text(text)


def cancel_payload(msg_id: int, text: str = "") -> bytes:
    """CANCEL; with text, fw 5+ pagers show HANDLED and the text instead of going idle
    (older firmware just goes idle)."""
    return struct.pack("<H", msg_id & 0xFFFF) + (_text(text) if text else b"")


# ---- payload parsers (pager -> hub)

def parse_ack_rx(p: bytes) -> dict:
    msg_id, rssi, snr = struct.unpack_from("<Hhb", p)
    return {"msg_id": msg_id, "rssi": rssi, "snr": snr}


def locate_payload(secs: int, text: str = "") -> bytes:
    return struct.pack("<H", secs & 0xFFFF) + (_text(text) if text else b"")


def find_payload(target: int, secs: int, text: str = "") -> bytes:
    return struct.pack("<HH", target, secs & 0xFFFF) + (_text(text) if text else b"")


def parse_found(p: bytes) -> dict:
    (target,) = struct.unpack_from("<H", p)
    return {"target": target}


def parse_ack_user(p: bytes) -> dict:
    (msg_id,) = struct.unpack_from("<H", p)
    return {"msg_id": msg_id}


def parse_status(p: bytes) -> dict:
    batt_mv, uptime_s, last_rssi, fw = struct.unpack_from("<HIhB", p)
    s = {"batt_mv": batt_mv, "uptime_s": uptime_s, "last_rssi": last_rssi, "fw": fw}
    if len(p) >= 13:                       # repeaters add a relay counter
        (s["relayed"],) = struct.unpack_from("<I", p, 9)
    elif len(p) >= 10:                     # pagers (fw 4+) add a flags byte
        s["assigned"] = bool(p[9] & SF_ASSIGNED)
    return s
