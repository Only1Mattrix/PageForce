#!/usr/bin/env python3
"""PageForce hub: sends FORCE pages through the hub modem, tracks delivery and
acknowledgement, and serves the teacher paging page to phones.

    python hub.py COM5                     console, phone web app and hub station
    python hub.py --station-only           setup station only, no modem (flash devices)
    python hub.py COM5 --no-web            console only
    python hub.py COM5 page 1 "Emma - Room 4 - Please come"

The hub station opens in this PC's browser (http://localhost:8080/station):
the teacher QR code, a live board, and USB flashing/setup for pagers,
repeaters and modems.

Settings (frequency, staff PIN, rooms, message actions) live in config.json; copy
config.example.json to start.

Console commands:
    page <id> <text>       Page Parent
    urgent <id> <text>     Emergency Page
    clothes <id> <text>    Needs Clothes
    message <id> <text>    General Message
    assign <id> <text>     give a pager to a family (shown on its idle screen)
    clear <id>             pager returned: back to its QR code
    assigned               which pager is with which family
    cancel <id>            withdraw the open page on that pager
    pagers                 last check-in from each pager and repeater
    freq [MHz]             show or set the FORCE frequency (modem only;
                           pagers and repeaters are set on their own consoles)
    raw                    toggle printing every frame
    quit
"""
from __future__ import annotations

import argparse
import collections
import json
import pathlib
import shlex
import sys
import threading
import time
from dataclasses import dataclass, field

import serial  # pip install pyserial

import desk
import force_proto as fp

HERE = pathlib.Path(__file__).resolve().parent

# Timing (seconds). Generous enough for a frame to cross a few repeaters.
RX_ACK_TIMEOUT = 2.0       # wait this long for ACK_RX before resending
MAX_SENDS = 5              # give up on delivery after this many tries
REPAGE_EVERY = 30          # resend an unacknowledged page this often
ESCALATE_AFTER = 120       # no ACK_USER after this long -> send a runner

DEFAULT_CONFIG = {
    "frequency_mhz": fp.DEFAULT_FREQ_MHZ,
    "staff_pin": "1234",
    "web_port": 8080,
    "rooms": ["Nursery", "Toddlers", "Pre-K", "K-1st", "2nd-3rd", "4th-5th"],
    # Rooms whose families get pagers at the pager desk (empty = all rooms)
    "desk_rooms": [],
    # Barcode scanner in serial (COM port) mode, e.g. "COM7"; empty = none
    "scanner_port": "",
    # The teacher app's four actions (brand guide: Page Parent, Emergency Page,
    # Needs Clothes, General Message). `text` is what the pager shows after the
    # child's name and room; General Message offers `choices`.
    "actions": {
        "page": {"label": "Page Parent", "text": "Please come to the classroom",
                 "description": "Routine request to return to the classroom."},
        "emergency": {"label": "Emergency Page", "text": "Please come right away",
                      "description": "Urgent request requiring immediate attention."},
        "clothes": {"label": "Needs Clothes", "text": "Change of clothes needed",
                    "description": "Specific request for a change of clothing."},
        "general": {"label": "General Message", "description": "Other non-urgent communication.",
                    "choices": ["Your child is asking for you", "Your child is upset",
                                "Please bring your child's bag", "Please bring a snack or bottle"],
                    "allow_custom": True},
    },
}


def actions(cfg: dict) -> dict:
    """The four actions, filled in from defaults; an old-style `messages`
    list becomes the General Message choices."""
    out = {k: dict(v) for k, v in DEFAULT_CONFIG["actions"].items()}
    for k, v in (cfg.get("actions") or {}).items():
        if k in out and isinstance(v, dict):
            out[k].update(v)
    if cfg.get("messages") and not (cfg.get("actions") or {}).get("general", {}).get("choices"):
        out["general"]["choices"] = list(cfg["messages"])
    return out


def load_config(path: pathlib.Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    else:
        print(f"(no {path.name} found - using defaults; copy config.example.json to customise)")
    return cfg


def ts() -> str:
    return time.strftime("%H:%M:%S")


@dataclass
class OpenPage:
    pager: int
    msg_id: int
    text: str
    kind: int
    room: str = ""
    child: str = ""
    sender: str = "console"
    created: float = field(default_factory=time.time)
    sends: int = 0
    last_send: float = 0.0
    delivered_at: float | None = None
    acked_at: float | None = None
    cancelled: bool = False
    escalated: bool = False
    undeliverable: bool = False
    rssi: int | None = None
    path: str = ""                 # "direct" or "via R1"

    @property
    def state(self) -> str:
        if self.cancelled:
            return "cancelled"
        if self.acked_at:
            return "acknowledged"
        if self.delivered_at:
            return "no_response" if self.escalated else "delivered"
        return "not_delivered" if self.undeliverable else "sending"

    def to_dict(self) -> dict:
        return {
            "msg_id": self.msg_id, "pager": self.pager, "text": self.text,
            "kind": fp.KIND_NAMES.get(self.kind, "page"), "urgent": self.kind == fp.KIND_EMERGENCY,
            "room": self.room, "child": self.child,
            "sender": self.sender, "created": self.created, "state": self.state,
            "delivered_at": self.delivered_at, "acked_at": self.acked_at,
            "path": self.path, "sends": self.sends,
        }


class Modem:
    """Line-protocol driver for the hub modem firmware (src/modem)."""

    def __init__(self, port: str, on_frame, on_log):
        self.ser = serial.Serial(port, 115200, timeout=0.2)
        self.on_frame = on_frame
        self.on_log = on_log
        self._txok = threading.Event()
        self._freq_reply = threading.Event()
        self._lock = threading.Lock()
        self._stop = False
        self.board = None
        self.freq = None
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        buf = b""
        while not self._stop:
            try:
                chunk = self.ser.read(256)
            except serial.SerialException as e:
                self.on_log(f"serial error: {e}")
                return
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode(errors="replace").strip()
                if line:
                    self._handle(line)

    def _handle(self, line: str):
        parts = line.split()
        if line.startswith("RX "):
            try:
                _, rssi, snr, hexdata = line.split(" ", 3)
                self.on_frame(bytes.fromhex(hexdata), int(rssi), int(snr))
            except ValueError:
                self.on_log(f"bad RX line: {line}")
        elif line == "TXOK":
            self._txok.set()
        elif line.startswith("TXERR"):
            self.on_log(f"modem {line}")
            self._txok.set()
        elif parts[0] in ("READY", "PONG"):
            self.board = parts[1] if len(parts) > 1 else "?"
            if parts[-1].replace(".", "", 1).isdigit():
                self.freq = float(parts[-1])
            self.on_log(f"modem: {line}")
        elif parts[0] == "FREQ" and len(parts) == 2:
            self.freq = float(parts[1])
            self._freq_reply.set()
        elif parts[0] == "FREQERR":
            self.on_log(f"modem {line}")
            self._freq_reply.set()
        elif line.startswith("#"):
            self.on_log(f"modem {line}")

    def _write(self, s: str):
        with self._lock:
            self.ser.write(s.encode())

    def send(self, frame: bytes):
        with self._lock:
            self._txok.clear()
            self.ser.write(f"TX {frame.hex().upper()}\n".encode())
            self._txok.wait(1.0)

    def ping(self, timeout=3.0) -> bool:
        self.board = None
        self._write("PING\n")
        end = time.time() + timeout
        while time.time() < end and self.board is None:
            time.sleep(0.05)
        return self.board is not None

    def set_freq(self, mhz: float) -> bool:
        self._freq_reply.clear()
        self._write(f"FREQ {mhz:.3f}\n")
        self._freq_reply.wait(2.0)
        return self.freq is not None and abs(self.freq - mhz) < 0.0005

    def close(self):
        self._stop = True
        self.ser.close()


class NullModem:
    """Stands in for the modem in --station-only mode: nothing is sent."""

    def __init__(self, port, on_frame, on_log):
        self.ser = None
        self.board = None
        self.freq = None
        on_log("station-only mode: no modem, paging disabled")

    def ping(self, timeout=0):
        return True

    def send(self, frame):
        raise ValueError("no modem connected (station-only mode)")

    def set_freq(self, mhz):
        self.freq = mhz
        return True

    def close(self):
        pass


class Hub:
    def __init__(self, port: str, config: dict, modem_cls=Modem):
        self.cfg = config
        self.seq = 0
        self.msg_id = int(time.time()) & 0xFFFF
        self.pages: dict[int, OpenPage] = {}          # open page per pager
        self.history: collections.deque[OpenPage] = collections.deque(maxlen=300)
        self.status: dict[int, dict] = {}             # last check-in per node
        self.assignments = desk.Assignments()         # pager -> family, saved to disk
        self._repair_at: dict[int, float] = {}        # last ASSIGN/CLEAR repair per pager
        self.raw = False
        self.lock = threading.RLock()
        self.modem = modem_cls(port, self._on_frame, self._log)
        if not self.modem.ping():
            self._log("no PONG from the modem - is the modem firmware flashed?")
        self._sync_frequency()
        threading.Thread(target=self._scheduler, daemon=True).start()

    def _sync_frequency(self):
        if isinstance(self.modem, NullModem):
            return
        want = float(self.cfg.get("frequency_mhz", fp.DEFAULT_FREQ_MHZ))
        have = getattr(self.modem, "freq", None)
        if have is not None and abs(have - want) < 0.0005:
            return
        if self.modem.set_freq(want):
            self._log(f"modem frequency set to {want:.3f} MHz (from config)")
        else:
            self._log(f"could not set modem frequency to {want:.3f} MHz")

    # ---------------------------------------------------------------- output

    def _log(self, msg: str):
        print(f"\r[{ts()}] {msg}")

    # ---------------------------------------------------------------- tx

    def _next_seq(self) -> int:
        self.seq = (self.seq + 1) & 0xFFFF
        return self.seq

    def _send(self, type_: int, dst: int, payload: bytes = b""):
        frame = fp.encode(type_, fp.ADDR_HUB, dst, self._next_seq(), payload)
        if self.raw:
            self._log(f"TX {fp.TYPE_NAMES[type_]} -> {dst} {frame.hex()}")
        self.modem.send(frame)

    def page(self, pager: int, text: str, kind=fp.KIND_PAGE, *,
             room: str = "", child: str = "", sender: str = "console") -> OpenPage:
        if not fp.is_pager(pager):
            raise ValueError(f"pager number must be 1-{0x0EFF}")
        with self.lock:
            self.msg_id = (self.msg_id + 1) & 0xFFFF or 1
            p = OpenPage(pager, self.msg_id, text, kind, room=room, child=child, sender=sender)
            old = self.pages.get(pager)
            if old and not old.acked_at:
                old.cancelled = True          # superseded by the new page
            self.pages[pager] = p
            self.history.appendleft(p)
        self._send_page(p)
        label = {fp.KIND_EMERGENCY: "EMERGENCY page", fp.KIND_CLOTHES: "clothes page",
                 fp.KIND_GENERAL: "message"}.get(kind, "page")
        who = f" [{sender}]" if sender != "console" else ""
        self._log(f"{label} -> pager {pager} (msg {p.msg_id}){who}: {text}")
        return p

    def _send_page(self, p: OpenPage):
        p.sends += 1
        p.last_send = time.time()
        self._send(fp.T_PAGE, p.pager, fp.page_payload(p.msg_id, p.text, p.kind))

    def _send_twice(self, type_: int, dst: int, payload: bytes = b""):
        # v1 has no ack for these; two sends ride over a single lost frame
        for _ in range(2):
            self._send(type_, dst, payload)
            time.sleep(0.3)

    def assign(self, pager: int, label: str, *, family: str = "",
               children: list[dict] | None = None, source: str = "console") -> dict:
        """Give a pager to a family. The pager's idle screen shows `label`."""
        if not fp.is_pager(pager):
            raise ValueError(f"pager number must be 1-{0x0EFF}")
        label = desk.clean(label, desk.LABEL_MAX)
        if not label:
            raise ValueError("nothing to show on the pager")
        rec = {"pager": pager, "label": label, "family": family,
               "children": children or [], "assigned_at": time.time(),
               "confirmed": False, "source": source}
        with self.lock:
            self.assignments.set(rec)
            self._repair_at[pager] = time.time()     # a STATUS already in flight isn't a miss
        self._send_twice(fp.T_ASSIGN, pager, fp.assign_payload(label))
        self._log(f"assign -> pager {pager}: {label}")
        return dict(rec)

    def clear(self, pager: int) -> dict | None:
        """Pager returned: forget the family and put its QR code back."""
        with self.lock:
            p = self.pages.pop(pager, None)
            if p and not p.acked_at:
                p.cancelled = True
            rec = self.assignments.remove(pager)
            self._repair_at[pager] = time.time()
        self._send_twice(fp.T_CLEAR, pager)
        self._log(f"clear -> pager {pager}" + (f" (was {rec['label']})" if rec else ""))
        return rec

    def cancel(self, pager: int, msg_id: int | None = None) -> bool:
        with self.lock:
            p = self.pages.get(pager)
            if not p or (msg_id is not None and p.msg_id != msg_id):
                return False
            self.pages.pop(pager)
            p.cancelled = True
        self._send_twice(fp.T_CANCEL, pager, fp.cancel_payload(p.msg_id))
        self._log(f"cancelled page {p.msg_id} on pager {pager}")
        return True

    # ---------------------------------------------------------------- rx

    def _on_frame(self, buf: bytes, rssi: int, snr: int):
        f = fp.decode(buf)
        if f is None:
            if self.raw:
                self._log(f"(not FORCE) {buf.hex()} rssi={rssi}")
            return
        if f.dst != fp.ADDR_HUB:
            return                                  # e.g. our own PAGE relayed back
        path = "direct" if not f.relayed else f"via {fp.node_name(f.via)}"
        if self.raw:
            self._log(f"RX {f.type_name} from {fp.node_name(f.src)} seq={f.seq} "
                      f"{path} rssi={rssi} snr={snr}")

        with self.lock:
            p = self.pages.get(f.src)
            if f.type == fp.T_ACK_RX:
                a = fp.parse_ack_rx(f.payload)
                if p and a["msg_id"] == p.msg_id and p.delivered_at is None and not p.cancelled:
                    p.delivered_at = time.time()
                    p.rssi = a["rssi"]
                    p.path = path
                    dt = p.delivered_at - p.created
                    self._log(f"DELIVERED  pager {f.src} in {dt:.1f}s, {path} "
                              f"(pager heard {a['rssi']} dBm, we heard {rssi} dBm)")
            elif f.type == fp.T_ACK_USER:
                a = fp.parse_ack_user(f.payload)
                if p and a["msg_id"] == p.msg_id and p.acked_at is None and not p.cancelled:
                    p.acked_at = time.time()
                    if p.delivered_at is None:
                        p.delivered_at, p.path = p.acked_at, path
                    dt = p.acked_at - p.created
                    self._log(f"ACKNOWLEDGED  pager {f.src} - parent pressed the button "
                              f"after {dt:.0f}s")
            elif f.type == fp.T_STATUS:
                s = fp.parse_status(f.payload)
                prev = self.status.get(f.src)
                # Keep the best (direct) path if we hear several copies
                s.update(heard=time.time(), rssi=rssi, snr=snr, path=path)
                self.status[f.src] = s
                if fp.is_pager(f.src) and "assigned" in s:
                    self._reconcile(f.src, s["assigned"])
                if prev is None:
                    extra = f", relayed {s['relayed']}" if "relayed" in s else ""
                    self._log(f"{fp.node_name(f.src)} checked in {path} "
                              f"(batt {s['batt_mv']} mV, {rssi} dBm{extra})")

    def _reconcile(self, pager: int, showing_family: bool):
        """Called (under the lock) on each pager STATUS. Confirms an assignment
        when the pager shows it, and repairs a pager that missed an ASSIGN or
        CLEAR (it was off, out of range, or rebooted without saved state)."""
        rec = self.assignments.get(pager)
        if rec and showing_family:
            if not rec.get("confirmed"):
                rec["confirmed"] = True
                self._log(f"pager {pager} is showing {rec['label']}")
            return
        if not rec and not showing_family:
            return
        now = time.time()
        if now - self._repair_at.get(pager, 0) < 5:   # the reply to our own send
            return
        self._repair_at[pager] = now
        if rec:
            rec["confirmed"] = False
            self._log(f"pager {pager} isn't showing {rec['label']} - resending")
            self._send(fp.T_ASSIGN, pager, fp.assign_payload(rec["label"]))
        else:
            self._log(f"pager {pager} shows a family the hub doesn't have - clearing it")
            self._send(fp.T_CLEAR, pager)

    # ---------------------------------------------------------------- retries

    def _scheduler(self):
        while True:
            time.sleep(0.2)
            now = time.time()
            with self.lock:
                pages = [p for p in self.pages.values() if not p.acked_at and not p.cancelled]
            for p in pages:
                if p.delivered_at is None:
                    if now - p.last_send < RX_ACK_TIMEOUT:
                        continue
                    if p.sends < MAX_SENDS:
                        self._send_page(p)
                        continue
                    if not p.undeliverable:
                        p.undeliverable = True
                        self._log(f"NOT DELIVERED  pager {p.pager} after {p.sends} tries "
                                  f"- out of range, off, or dead battery")
                    if now - p.last_send >= REPAGE_EVERY:
                        self._send_page(p)
                else:
                    if now - p.last_send >= REPAGE_EVERY:
                        self._send_page(p)
                    if not p.escalated and now - p.created >= ESCALATE_AFTER:
                        p.escalated = True
                        self._log(f"NO RESPONSE  pager {p.pager} delivered but not "
                                  f"acknowledged after {ESCALATE_AFTER}s - send a runner")

    # ---------------------------------------------------------------- views

    def snapshot_pages(self, room: str | None = None, limit: int = 30) -> list[dict]:
        with self.lock:
            items = [p for p in self.history if room is None or p.room == room]
            return [p.to_dict() for p in items[:limit]]

    def print_pagers(self):
        if not self.status:
            print("  nothing heard yet (pagers and repeaters check in about once a minute)")
            return
        print(f"  {'node':>9}  {'last heard':>10}  {'batt':>7}  {'rssi':>5}  {'snr':>4}  path")
        for addr in sorted(self.status):
            s = self.status[addr]
            ago = int(time.time() - s["heard"])
            extra = f"  relayed {s['relayed']}" if "relayed" in s else ""
            print(f"  {fp.node_name(addr):>9}  {ago:>9}s  {s['batt_mv']:>5}mV  {s['rssi']:>5}  "
                  f"{s['snr']:>4}  {s['path']}{extra}")


CONSOLE_KINDS = {"page": fp.KIND_PAGE, "urgent": fp.KIND_EMERGENCY,
                 "clothes": fp.KIND_CLOTHES, "message": fp.KIND_GENERAL}


def run_console(hub: Hub):
    print(__doc__.split("Console commands:")[1])
    while True:
        try:
            line = input("force> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        try:
            parts = shlex.split(line)
        except ValueError as e:
            print(f"  {e}")
            continue
        cmd, args = parts[0].lower(), parts[1:]
        try:
            if cmd in CONSOLE_KINDS and len(args) >= 2:
                hub.page(int(args[0]), " ".join(args[1:]), CONSOLE_KINDS[cmd])
            elif cmd == "assign" and len(args) >= 2:
                hub.assign(int(args[0]), " ".join(args[1:]))
            elif cmd == "clear" and len(args) == 1:
                hub.clear(int(args[0]))
            elif cmd == "cancel" and len(args) == 1:
                if not hub.cancel(int(args[0])):
                    print(f"  no open page on pager {args[0]}")
            elif cmd == "pagers":
                hub.print_pagers()
            elif cmd == "assigned":
                items = hub.assignments.all()
                if not items:
                    print("  no pagers assigned")
                for a in sorted(items, key=lambda a: a["pager"]):
                    ok = "on pager" if a.get("confirmed") else "not confirmed yet"
                    print(f"  pager {a['pager']:>3}  {a['label']}  ({ok})")
            elif cmd == "freq":
                if args:
                    f = float(args[0])
                    if not fp.FREQ_MIN_MHZ <= f <= fp.FREQ_MAX_MHZ:
                        print(f"  must be {fp.FREQ_MIN_MHZ}-{fp.FREQ_MAX_MHZ} MHz")
                    elif hub.modem.set_freq(f):
                        print(f"  modem now on {f:.3f} MHz - set every pager and repeater to match,")
                        print("  and update frequency_mhz in config.json")
                else:
                    print(f"  modem frequency: {hub.modem.freq} MHz")
            elif cmd == "raw":
                hub.raw = not hub.raw
                print(f"  raw frame logging {'on' if hub.raw else 'off'}")
            elif cmd in ("quit", "exit", "q"):
                return
            else:
                print("  commands: page | urgent | clothes | message | assign | clear | assigned | cancel | pagers | freq | raw | quit")
        except ValueError as e:
            print(f"  {e}")


def main():
    ap = argparse.ArgumentParser(description="PageForce hub (FORCE protocol)")
    ap.add_argument("port", nargs="?", help="hub modem serial port, e.g. COM5 or /dev/ttyACM0")
    ap.add_argument("command", nargs="*", help='one-shot: page <id> "<text>"')
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--no-web", action="store_true", help="don't start the phone web app")
    ap.add_argument("--raw", action="store_true", help="print every frame")
    ap.add_argument("--station-only", action="store_true",
                    help="run the setup station without a modem (to flash devices, including the modem)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the hub station page")
    a = ap.parse_args()
    if not a.port and not a.station_only:
        ap.error("give the modem's port (e.g. COM5), or use --station-only")

    cfg = load_config(pathlib.Path(a.config))
    hub = Hub(a.port, cfg, modem_cls=NullModem if a.station_only else Modem)
    hub.raw = a.raw
    try:
        if a.command:
            if len(a.command) >= 3 and a.command[0] in CONSOLE_KINDS:
                p = hub.page(int(a.command[1]), " ".join(a.command[2:]), CONSOLE_KINDS[a.command[0]])
                print("  waiting for the parent to press the button (Ctrl+C to stop)")
                while not p.acked_at:
                    time.sleep(0.2)
            else:
                sys.exit('one-shot usage: hub.py PORT page <id> "<text>"')
        else:
            if not a.no_web:
                import station
                import web
                web.start(hub, cfg, station=station.Station(hub, cfg),
                          open_browser=not a.no_browser)
            run_console(hub)
    except KeyboardInterrupt:
        pass
    finally:
        hub.modem.close()


if __name__ == "__main__":
    main()
