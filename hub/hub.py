#!/usr/bin/env python3
"""PageForce hub: sends FORCE pages through the hub modem, tracks delivery and
acknowledgement, and serves the teacher paging page to phones.

    python hub.py                          find the hub radio, start everything
    python hub.py COM5                     use that port for the hub radio
    python hub.py --no-web                 console only
    python hub.py COM5 page 1 "Emma - Room 4 - Please come"

The hub radio (a Heltec with the hub modem firmware) is found on USB by
itself, and reconnected if it's unplugged. The hub station opens in this
PC's browser (http://localhost:8080/station): the teacher QR code, a live
board, USB flashing/setup for pagers, repeaters and the hub radio, and
Settings (staff PIN, rooms, page wording, barcode scanner), saved to
config.json.

Console commands:
    page <id> <text>       Page Parent
    urgent <id> <text>     Emergency Page
    clothes <id> <text>    Needs Clothes
    message <id> <text>    General Message
    assign <id> <text>     give a pager to a family (shown on its idle screen)
    clear <id>             pager returned: back to its QR code
    assigned               which pager is with which family
    guard <id> <name>      make a pager a security staff pager
    security [text]        Call Security: page every security pager
    secalert [text]        Security Emergency: every security pager, urgent
    find <id>              ask security to find a pager (hotter/colder search)
    unfind <id>            stop that search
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
import uuid
from dataclasses import dataclass, field

import serial  # pip install pyserial

import desk
import events
import force_proto as fp

import paths

HERE = paths.HERE
LOG_DIR = paths.LOGS

# Timing (seconds). Generous enough for a frame to cross a few repeaters.
BATT_LOW_MV = 3550          # a pager or repeater below this is logged as low battery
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
        # Sent to every pager assigned to security staff at the pager desk
        "security": {"label": "Call Security", "text": "Security needed",
                     "description": "Pages everyone on security duty. The first to respond takes it."},
        "security_emergency": {"label": "Security Emergency", "text": "SECURITY EMERGENCY - come now",
                               "description": "Urgent. Every security pager alerts until each one responds."},
    },
}


def actions(cfg: dict) -> dict:
    """The page actions, filled in from defaults; an old-style `messages`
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
        print(f"(no {path.name} yet - using defaults; set the staff PIN and rooms in the hub's Settings)")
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
    group: str = ""                # security call sent to several pagers at once
    staff: str = ""                # security staff member's name on this pager
    taken: bool = False            # another guard answered this security call first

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
            "kind": fp.KIND_NAMES.get(self.kind, "page"), "urgent": fp.is_urgent(self.kind),
            "room": self.room, "child": self.child,
            "sender": self.sender, "created": self.created, "state": self.state,
            "delivered_at": self.delivered_at, "acked_at": self.acked_at,
            "path": self.path, "sends": self.sends, "staff": self.staff,
        }


def group_dict(members: list[OpenPage]) -> dict:
    """One teacher-facing entry for a security call sent to several pagers."""
    first = members[0]
    acked = sorted((m for m in members if m.acked_at), key=lambda m: m.acked_at)
    live = [m for m in members if not m.cancelled]
    if acked:
        state = "acknowledged"
    elif not live:
        state = "cancelled"
    elif any(m.delivered_at for m in live):
        state = "no_response" if all(m.escalated for m in live if m.delivered_at) else "delivered"
    elif all(m.undeliverable for m in live):
        state = "not_delivered"
    else:
        state = "sending"
    d = first.to_dict()
    d.update({
        "group": first.group, "pager": None, "state": state,
        "responders": [m.staff or f"pager {m.pager}" for m in acked],
        "acked_at": acked[0].acked_at if acked else None,
        "delivered_at": min((m.delivered_at for m in members if m.delivered_at), default=None),
        "recipients": [{"pager": m.pager, "staff": m.staff,
                        "state": "taken" if m.taken else m.state} for m in members],
    })
    return d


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
        self.alive = True              # False once the port fails (unplugged)
        self.board = None
        self.freq = None
        self.fw = None                 # from PONG; 7+ understands HUB / BYE (screen)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        buf = b""
        while not self._stop:
            try:
                chunk = self.ser.read(256)
            except (serial.SerialException, OSError, TypeError, AttributeError) as e:
                if not self._stop:
                    self.on_log(f"radio: serial error ({e})")
                self.alive = False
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
            if parts[0] == "PONG" and len(parts) > 2 and parts[2].isdigit():
                self.fw = int(parts[2])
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
            try:
                self.ser.write(f"TX {frame.hex().upper()}\n".encode())
            except (serial.SerialException, OSError) as e:
                self.alive = False
                raise ValueError(f"The hub's radio isn't responding ({e})")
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

    def heartbeat(self, pagers: int, open_pages: int):
        """Tell the modem the hub software is running, for its screen (fw 7+)."""
        if (self.fw or 0) >= 7:
            self._write(f"HUB {pagers} {open_pages}\n")

    def bye(self):
        if (self.fw or 0) >= 7:
            try:
                self._write("BYE\n")
                self.ser.flush()
            except (serial.SerialException, OSError):
                pass

    def close(self):
        self._stop = True
        try:
            self.ser.close()
        except Exception:
            pass


class RadioLink:
    """The hub's radio (the Heltec modem). Finds it on USB by itself, so nobody
    has to know its COM port; reconnects when it's plugged back in; and lets go
    of the port while the setup station reflashes it."""

    RETRY_S = 3
    HEARTBEAT_S = 5                            # the modem shows "Hub connected" while these arrive

    def __init__(self, port: str | None, on_frame, on_log, on_connect, on_event=None, stats=None):
        self.fixed_port = port                 # None = find it automatically
        self.on_frame, self.on_log, self.on_connect = on_frame, on_log, on_connect
        self.on_event = on_event or (lambda *a, **k: None)
        self.stats = stats or (lambda: (0, 0))  # (pagers online, open pages), for the modem's screen
        self._beat = 0.0
        self.m: Modem | None = None
        self.port: str | None = None
        self.info: dict | None = None          # its INFO line (board, fw, mac, freq)
        self.paused = False
        self.station = None                    # set by the station, to skip ports it's flashing
        self._not_modem: dict[str, int] = {}   # port -> pid, known not to be a modem
        self._warned = False
        self._lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    # what the rest of the hub reads
    @property
    def connected(self) -> bool:
        return self.m is not None and self.m.alive and not self.paused

    @property
    def ser(self):
        return self.m.ser if self.m else None

    @property
    def board(self):
        return self.m.board if self.m else None

    @property
    def freq(self):
        return self.m.freq if self.m else None

    def state(self) -> dict:
        return {"connected": self.connected, "paused": self.paused, "port": self.port,
                "board": self.board, "freq": self.freq,
                "fw": (self.info or {}).get("fw"), "mac": (self.info or {}).get("mac")}

    def send(self, frame: bytes):
        m = self.m
        if self.paused:
            raise ValueError("The hub's radio is being updated - try again in a minute")
        if not m or not m.alive:
            raise ValueError("The hub's radio isn't connected - check the Heltec's USB cable")
        m.send(frame)

    def ping(self, timeout=3.0) -> bool:
        return bool(self.m and self.m.ping(timeout))

    def set_freq(self, mhz: float) -> bool:
        return bool(self.m and self.m.set_freq(mhz))

    # the setup station pauses the link to reflash the modem
    def pause(self):
        with self._lock:
            self.paused = True
            if self.m:
                self.m.close()
                self.m = None
        self.on_log("radio: paused while the hub modem is set up")

    def resume(self):
        self.paused = False
        self._not_modem.clear()
        self.on_log("radio: looking for the hub modem again")

    def close(self):
        self.paused = True
        if self.m:
            self.m.bye()                       # modem screen: back to "Waiting for the hub"
            self.m.close()

    # ---------------------------------------------------------------- background
    def _run(self):
        while True:
            try:
                self._step()
            except Exception as e:             # never let the link thread die
                self.on_log(f"radio: {e}")
            time.sleep(self.RETRY_S if not self.connected else 1)

    def _step(self):
        if self.connected and time.time() - self._beat >= self.HEARTBEAT_S:
            self._beat = time.time()
            try:
                self.m.heartbeat(*self.stats())
            except (serial.SerialException, OSError):
                pass                           # the reader notices a dead port
        if self.paused or self.connected:
            return
        if self.m:                             # it was connected and the port failed
            self.on_log(f"radio: lost the hub modem on {self.port} - is it unplugged?")
            self.on_event("radio_lost", port=self.port)
            self.m.close()
            self.m = None
            self._warned = False
        port, info = self._find()
        if not port:
            if not self._warned:
                self.on_log("radio: no hub modem found - plug in the Heltec with the hub modem firmware")
                self._warned = True
            return
        with self._lock:
            if self.paused:
                return
            m = Modem(port, self.on_frame, self.on_log)
            if not m.ping():
                m.close()
                self.on_log(f"radio: {port} didn't answer PING")
                return
            self.m, self.port, self.info, self._warned = m, port, info, False
        self.on_log(f"radio: connected to the hub modem on {port} ({m.board})")
        self.on_event("radio_connected", port=port, board=m.board)
        self.on_connect()

    def _find(self) -> tuple[str | None, dict | None]:
        import station as st
        busy = set(getattr(self.station, "busy_ports", set()) or set())
        if self.fixed_port:
            return self.fixed_port, None
        present = {}
        for p in st.espressif_ports(exclude=busy):
            present[p.device] = p.pid
            if self._not_modem.get(p.device) == p.pid:
                continue                       # already asked: a pager or repeater
            try:
                info = st.identify(p.device, wait=1.5)
            except Exception:
                continue                       # busy (the station may be asking it): next round
            if info and info.get("role") == "modem":
                return p.device, info
            self._not_modem[p.device] = p.pid
        for gone in set(self._not_modem) - set(present):
            self._not_modem.pop(gone)          # unplugged: ask again if it comes back
        return None, None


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
    def __init__(self, port: str | None, config: dict, modem_cls=None, event_store=None):
        self.logbuf: collections.deque = collections.deque(maxlen=400)   # recent log, for the station
        self.cfg = config
        # what happened, for the Reports tab and the sealed audit log
        self.events = event_store or events.EventStore(
            retention_days=int(config.get("name_retention_days", 90)))
        self._batt_warned: dict[int, float] = {}
        self.seq = 0
        self.msg_id = int(time.time()) & 0xFFFF
        self.pages: dict[int, OpenPage] = {}          # open page per pager
        self.history: collections.deque[OpenPage] = collections.deque(maxlen=300)
        self.groups: dict[str, list[OpenPage]] = {}   # security calls: group id -> its pages
        self.locates: dict[int, dict] = {}            # find my pager: target pager -> search
        self.find_groups: dict[str, int] = {}         # security call id -> pager being found
        self.status: dict[int, dict] = {}             # last check-in per node
        self.assignments = desk.Assignments()         # pager -> family, saved to disk
        self._repair_at: dict[int, float] = {}        # last ASSIGN/CLEAR repair per pager
        self.raw = False
        self.lock = threading.RLock()
        if modem_cls is None:
            # the real radio: found and reconnected automatically
            self.modem = RadioLink(port, self._on_frame, self._log, self._sync_frequency,
                                   on_event=lambda t, **kw: self.ev(t, **kw), stats=self._screen_stats)
        else:
            self.modem = modem_cls(port, self._on_frame, self._log)
            if not self.modem.ping():
                self._log("no PONG from the modem - is the modem firmware flashed?")
            self._sync_frequency()
        threading.Thread(target=self._scheduler, daemon=True).start()
        self.ev("hub_started", detail_version=getattr(fp, "PROTO_VERSION", 1))

    def ev(self, type_: str, p: "OpenPage | None" = None, **f):
        """Record an event, filled in from a page where there is one."""
        if p is not None:
            f.setdefault("pager", p.pager)
            f.setdefault("room", p.room or None)
            f.setdefault("child", p.child or None)
            f.setdefault("kind", fp.KIND_NAMES.get(p.kind, "page"))
            f.setdefault("text", p.text)
            f.setdefault("actor", p.sender)
            f.setdefault("ref", p.group or str(p.msg_id))
            if p.staff:
                f.setdefault("staff", p.staff)
            rec = self.assignments.get(p.pager)
            if rec and rec.get("family"):
                f.setdefault("family", rec["family"])
        self.events.record(type_, **{k.replace("detail_", ""): v for k, v in f.items()})

    def _screen_stats(self) -> tuple[int, int]:
        """Pagers heard in the last 15 minutes, and pages still open, for the modem's screen."""
        now = time.time()
        with self.lock:
            pagers = sum(1 for a, s in self.status.items()
                         if fp.is_pager(a) and now - s.get("heard", 0) < 900)
            return pagers, len(self.pages)

    def radio_state(self) -> dict:
        m = self.modem
        if hasattr(m, "state"):
            return m.state()
        return {"connected": not isinstance(m, NullModem), "paused": False, "port": None,
                "board": getattr(m, "board", None), "freq": getattr(m, "freq", None)}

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
        line = f"[{ts()}] {msg}"
        self.logbuf.append((time.time(), msg))
        if sys.stdout:                        # no console when run as the windowed app
            try:
                print("\r" + line, flush=True)
            except (OSError, ValueError):
                pass
        try:                                  # one file per day, for troubleshooting
            LOG_DIR.mkdir(exist_ok=True)
            with open(LOG_DIR / f"hub-{time.strftime('%Y-%m-%d')}.log", "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass

    # ---------------------------------------------------------------- tx

    def _next_seq(self) -> int:
        self.seq = (self.seq + 1) & 0xFFFF
        return self.seq

    def _send(self, type_: int, dst: int, payload: bytes = b""):
        frame = fp.encode(type_, fp.ADDR_HUB, dst, self._next_seq(), payload)
        if self.raw:
            self._log(f"TX {fp.TYPE_NAMES[type_]} -> {dst} {frame.hex()}")
        self.modem.send(frame)

    def _need_modem(self):
        if isinstance(self.modem, NullModem):
            raise ValueError("station-only mode: no hub modem. Restart the hub normally to page")
        if not getattr(self.modem, "connected", True):
            if getattr(self.modem, "paused", False):
                raise ValueError("The hub's radio is being updated - try again in a minute")
            raise ValueError("The hub's radio isn't connected - check the Heltec's USB cable")

    def page(self, pager: int, text: str, kind=fp.KIND_PAGE, *,
             room: str = "", child: str = "", sender: str = "console") -> OpenPage:
        self._need_modem()
        if not fp.is_pager(pager):
            raise ValueError(f"pager number must be 1-{0x0EFF}")
        with self.lock:
            p = self._open(pager, text, kind, room=room, child=child, sender=sender)
            self.history.appendleft(p)
        self.ev("page_sent", p)
        self._send_page(p)
        label = {fp.KIND_EMERGENCY: "EMERGENCY page", fp.KIND_CLOTHES: "clothes page",
                 fp.KIND_GENERAL: "message"}.get(kind, "page")
        who = f" [{sender}]" if sender != "console" else ""
        self._log(f"{label} -> pager {pager} (msg {p.msg_id}){who}: {text}")
        return p

    def _open(self, pager: int, text: str, kind: int, **kw) -> OpenPage:
        """New open page on a pager (under the lock); supersedes an unanswered one."""
        self.msg_id = (self.msg_id + 1) & 0xFFFF or 1
        p = OpenPage(pager, self.msg_id, text, kind, **kw)
        old = self.pages.get(pager)
        if old and not old.acked_at:
            old.cancelled = True
        self.pages[pager] = p
        return p

    def security_on_duty(self) -> list[dict]:
        with self.lock:
            return [{"pager": a["pager"], "name": a.get("staff", "")}
                    for a in sorted(self.assignments.all(), key=lambda a: a["pager"])
                    if a.get("role") == "security"]

    def page_security(self, text: str, kind: int = fp.KIND_SECURITY, *,
                      room: str = "", sender: str = "console") -> list[OpenPage]:
        """Page every security staff pager at once. For Call Security the first
        guard to respond takes it and the others' pagers stop; a Security
        Emergency keeps alerting each pager until that guard responds."""
        self._need_modem()
        guards = self.security_on_duty()
        if not guards:
            raise ValueError("No security staff are on duty. Assign a security pager at the pager desk.")
        with self.lock:
            group = uuid.uuid4().hex[:10]
            members = [self._open(g["pager"], text, kind, room=room, sender=sender,
                                  group=group, staff=g["name"]) for g in guards]
            self.history.appendleft(members[0])     # the group shows once in the history
            self.groups[group] = members
        self.ev("security_call", members[0], pager=None, staff=", ".join(g["name"] for g in guards) or None,
                pagers=[g["pager"] for g in guards])
        for p in members:
            self._send_page(p)
        names = ", ".join(g["name"] or f"pager {g['pager']}" for g in guards)
        label = "SECURITY EMERGENCY" if fp.is_urgent(kind) else "security call"
        self._log(f"{label} -> {names}" + (f" [{sender}]" if sender != "console" else "") + f": {text}")
        return members

    def cancel_group(self, group: str) -> bool:
        with self.lock:
            members = self.groups.get(group)
            if not members:
                return False
            live = [m for m in members if not m.acked_at and not m.cancelled]
            for m in live:
                m.cancelled = True
                if self.pages.get(m.pager) is m:
                    self.pages.pop(m.pager)
        for m in live:
            self._send_twice(fp.T_CANCEL, m.pager, fp.cancel_payload(m.msg_id))
        self._log(f"cancelled security call {group}")
        if members:
            self.ev("page_cancelled", members[0], pager=None)
        t = self.find_groups.get(group)
        loc = self.locates.get(t) if t is not None else None
        if loc and loc["group"] == group and loc["state"] in ("paging", "searching"):
            self.stop_find(t, "stopped")
        return True

    # ---------------------------------------------------------------- find my pager

    LOCATE_SECS = 600              # a search runs at most 10 minutes
    LOCATE_RESEND = 30             # resend LOCATE/FIND this often (they may have missed it)

    def start_find(self, target: int, *, room: str = "", sender: str = "console") -> dict:
        """Ask security to find a pager: its owner isn't answering, or it's lost.
        The pager beacons and shows "we're looking for you"; the first guard to
        respond gets the hotter/colder finder on their pager."""
        self._need_modem()
        if not fp.is_pager(target):
            raise ValueError(f"pager number must be 1-{0x0EFF}")
        with self.lock:
            cur = self.locates.get(target)
            if cur and cur["state"] in ("paging", "searching"):
                return dict(cur)
            rec = self.assignments.get(target)
            if rec and rec.get("role") == "security":
                raise ValueError("That's a security pager")
            st = self.status.get(target)
        who = (rec or {}).get("label", "")
        zone = ""
        if st:
            zone = "near the hub" if st.get("path") == "direct" else f"near {st['path'].replace('via ', '')}"
        text = " - ".join(x for x in (f"Find pager {target:02d}", who, room, zone) if x)[:fp.MAX_TEXT]
        members = self.page_security(text, fp.KIND_SECURITY, room=room, sender=sender)
        loc = {"target": target, "room": room, "sender": sender, "group": members[0].group,
               "state": "paging", "guard": "", "guard_pager": None, "started": time.time(),
               "ended": None, "last_sent": 0.0, "label": who, "zone": zone}
        with self.lock:
            self.locates[target] = loc
            self.find_groups[loc["group"]] = target
        self._send_locate(loc)
        self._log(f"FIND pager {target}: security paged ({text})")
        self.ev("find_started", pager=target, room=room or None, actor=sender, ref=loc["group"],
                family=(rec or {}).get("family") or None, text=text, zone=zone or None)
        return dict(loc)

    def _send_locate(self, loc: dict):
        loc["last_sent"] = time.time()
        self._send(fp.T_LOCATE, loc["target"], fp.locate_payload(self.LOCATE_SECS))
        if loc.get("guard_pager"):
            self._send(fp.T_FIND, loc["guard_pager"],
                       fp.find_payload(loc["target"], self.LOCATE_SECS, loc["label"] or loc["room"]))

    def _start_finder(self, guard: OpenPage):
        """A guard answered a find call: their pager becomes the finder."""
        with self.lock:
            target = self.find_groups.get(guard.group)
            loc = self.locates.get(target) if target else None
            if not loc or loc["state"] not in ("paging", "searching") or loc["guard_pager"]:
                return
            loc.update(state="searching", guard=guard.staff or f"pager {guard.pager}", guard_pager=guard.pager)
        self._log(f"FIND pager {target}: {loc['guard']} is looking")
        self.ev("find_searching", pager=target, staff=loc["guard"], room=loc["room"] or None, ref=loc["group"])
        threading.Thread(target=lambda: (time.sleep(0.6), self._send_locate(loc)), daemon=True).start()

    def stop_find(self, target: int, how: str = "stopped") -> dict | None:
        """End a search: how is found, stopped or timeout."""
        with self.lock:
            loc = self.locates.get(target)
            if not loc or loc["state"] not in ("paging", "searching"):
                return None
            loc.update(state=how, ended=time.time())
            group = loc["group"]
            unanswered = loc["guard_pager"] is None
        def send():
            self._send_twice(fp.T_LOCATE, target, fp.locate_payload(0))
            if loc["guard_pager"]:
                self._send_twice(fp.T_FIND, loc["guard_pager"], fp.find_payload(target, 0))
            if unanswered:
                self.cancel_group(group)          # nobody had answered: stop the security call too
        threading.Thread(target=send, daemon=True).start()
        self._log(f"FIND pager {target}: {how}" + (f" ({loc['guard']})" if loc["guard"] else ""))
        self.ev("find_ended", pager=target, staff=loc["guard"] or None, room=loc["room"] or None,
                ref=loc["group"], how=how, seconds=int(loc["ended"] - loc["started"]))
        return dict(loc)

    def locate_info(self, target: int, since: float = 0) -> dict | None:
        loc = self.locates.get(target)
        if not loc or loc["started"] < since:
            return None
        return {k: loc[k] for k in ("state", "guard", "started", "ended", "zone")}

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
               children: list[dict] | None = None, source: str = "console",
               role: str = "", staff: str = "") -> dict:
        """Give a pager to a family. The pager's idle screen shows `label`."""
        self._need_modem()
        if not fp.is_pager(pager):
            raise ValueError(f"pager number must be 1-{0x0EFF}")
        label = desk.clean(label, desk.LABEL_MAX)
        if not label:
            raise ValueError("nothing to show on the pager")
        rec = {"pager": pager, "label": label, "family": family,
               "children": children or [], "assigned_at": time.time(),
               "confirmed": False, "source": source}
        if role:
            rec.update(role=role, staff=staff)
        with self.lock:
            self.assignments.set(rec)
            self._repair_at[pager] = time.time()     # a STATUS already in flight isn't a miss
        self._send_twice(fp.T_ASSIGN, pager, fp.assign_payload(label))
        self._log(f"assign -> pager {pager}: {label}")
        self.ev("pager_assigned", pager=pager, family=family or None, staff=staff or None, actor=source,
                child=", ".join(c["name"] for c in (children or [])) or None,
                room=", ".join(sorted({c["room"] for c in (children or []) if c.get("room")})) or None,
                role=role or None)
        return dict(rec)

    def clear(self, pager: int) -> dict | None:
        """Pager returned: forget the family and put its QR code back."""
        self._need_modem()
        with self.lock:
            p = self.pages.pop(pager, None)
            if p and not p.acked_at:
                p.cancelled = True
            rec = self.assignments.remove(pager)
            self._repair_at[pager] = time.time()
        self._send_twice(fp.T_CLEAR, pager)
        self._log(f"clear -> pager {pager}" + (f" (was {rec['label']})" if rec else ""))
        if rec:
            self.ev("pager_returned", pager=pager, family=rec.get("family") or None, staff=rec.get("staff") or None,
                    child=", ".join(c["name"] for c in rec.get("children", [])) or None,
                    minutes=int((time.time() - rec.get("assigned_at", time.time())) / 60))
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
        self.ev("page_cancelled", p)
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

        stop: list[OpenPage] = []
        update: list[OpenPage] = []
        evs: list = []                         # events to record once the lock is released
        finder: OpenPage | None = None
        found: int | None = None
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
                    evs.append(("page_delivered", p, {"seconds": round(dt, 1), "path": path,
                                                      "rssi": a["rssi"]}))
            elif f.type == fp.T_ACK_USER:
                a = fp.parse_ack_user(f.payload)
                if p and a["msg_id"] == p.msg_id and p.acked_at is None and not p.cancelled:
                    p.acked_at = time.time()
                    if p.delivered_at is None:
                        p.delivered_at, p.path = p.acked_at, path
                    dt = p.acked_at - p.created
                    who = p.staff or "parent"
                    evs.append(("security_responded" if p.group else "page_acknowledged", p,
                                {"seconds": round(dt, 1)}))
                    self._log(f"ACKNOWLEDGED  pager {f.src} - {who} pressed the button "
                              f"after {dt:.0f}s")
                    if p.group in self.find_groups:
                        finder = p
                    loc = self.locates.get(f.src)
                    if loc and loc["state"] in ("paging", "searching") and not p.group:
                        found = f.src                    # the parent answered the page itself
                    if p.group:
                        responder = p.staff or f"pager {p.pager}"
                        for m in self.groups.get(p.group, []):
                            if m is p or m.acked_at or m.cancelled:
                                continue
                            if p.kind == fp.KIND_SECURITY:
                                # first guard takes a routine call: the others see who did
                                m.cancelled = m.taken = True
                                if self.pages.get(m.pager) is m:
                                    self.pages.pop(m.pager)
                                stop.append(m)
                            else:
                                # emergency: everyone still comes, but they see who's on the way
                                update.append(m)
            elif f.type == fp.T_FOUND:
                t = fp.parse_found(f.payload)["target"]
                loc = self.locates.get(t)
                if loc and loc["state"] in ("paging", "searching") and f.src in (t, loc["guard_pager"]):
                    found = t
            elif f.type == fp.T_STATUS:
                s = fp.parse_status(f.payload)
                prev = self.status.get(f.src)
                # Keep the best (direct) path if we hear several copies
                s.update(heard=time.time(), rssi=rssi, snr=snr, path=path)
                self.status[f.src] = s
                mv = s.get("batt_mv") or 0
                if 2500 < mv < BATT_LOW_MV and time.time() - self._batt_warned.get(f.src, 0) > 6 * 3600:
                    self._batt_warned[f.src] = time.time()
                    evs.append(("battery_low", None, {"pager": f.src if fp.is_pager(f.src) else None,
                                                      "node": fp.node_name(f.src), "mv": mv}))
                if fp.is_pager(f.src) and "assigned" in s:
                    self._reconcile(f.src, s["assigned"])
                if prev is None:
                    extra = f", relayed {s['relayed']}" if "relayed" in s else ""
                    self._log(f"{fp.node_name(f.src)} checked in {path} "
                              f"(batt {s['batt_mv']} mV, {rssi} dBm{extra})")
        for t, pg, extra in evs:
            self.ev(t, pg, **extra) if pg is not None else self.ev(t, **extra)
        if stop or update:
            self._tell_other_guards(p, stop, update)
        if finder:
            self._start_finder(finder)
        if found is not None:
            self.stop_find(found, "found")

    def _tell_other_guards(self, p: OpenPage, stop: list[OpenPage], update: list[OpenPage]):
        """One guard answered a security call. Routine call: the others' pagers
        stop and show "Steve is responding". Emergency: the others keep alerting
        (each must still respond), with "Steve responding" added to the message."""
        who = p.staff or f"Pager {p.pager}"
        if stop:
            names = ", ".join(m.staff or f"pager {m.pager}" for m in stop)
            self._log(f"security call taken by {who}; telling {names}")
            target = self.find_groups.get(p.group)
            doing = f"{who} is finding pager {target:02d}" if target else f"{who} is responding"
            note = " - ".join(x for x in (p.room, doing) if x)
            threading.Thread(target=lambda: [self._send_twice(fp.T_CANCEL, m.pager,
                                                             fp.cancel_payload(m.msg_id, note))
                                             for m in stop], daemon=True).start()
        fresh = []
        with self.lock:
            for m in update:
                if m.acked_at or m.cancelled:
                    continue
                n = self._open(m.pager, f"{m.text} - {who} responding"[:fp.MAX_TEXT], m.kind,
                               room=m.room, sender=m.sender, group=m.group, staff=m.staff)
                n.created = m.created                  # escalation still counts from the first page
                members = self.groups.get(m.group, [])
                members[members.index(m)] = n
                fresh.append(n)
        for n in fresh:
            self._send_page(n)
        if fresh:
            self._log(f"{who} is responding to the security emergency; updated "
                      + ", ".join(n.staff or f"pager {n.pager}" for n in fresh))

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

    def _air_beacon(self, now: float):
        """A tiny frame from the hub every `air_beacon_s` seconds (default 30), sent
        with hops 0 so nothing relays it. Repeater screens show its signal, which is
        how you tell a spot reaches the hub. Pagers ignore it."""
        every = float(self.cfg.get("air_beacon_s", 30) or 0)
        if every <= 0 or now - self._last_air_beacon < every:
            return
        if isinstance(self.modem, NullModem) or not getattr(self.modem, "connected", True):
            return
        self._last_air_beacon = now
        frame = fp.encode(fp.T_BEACON, fp.ADDR_HUB, fp.ADDR_BROADCAST, self._next_seq(), hops=0)
        self.modem.send(frame)

    def _scheduler(self):
        self._last_air_beacon = time.time() - float(self.cfg.get("air_beacon_s", 30) or 0) + 5
        while True:
            time.sleep(0.2)
            now = time.time()
            try:
                self._air_beacon(now)
            except Exception as e:        # unplugged mid-send: the radio link reconnects by itself
                self._log(f"air beacon: {e}")
            with self.lock:
                pages = [p for p in self.pages.values() if not p.acked_at and not p.cancelled]
            for p in pages:
                try:
                    self._retry(p, now)
                except Exception as e:    # e.g. modem unplugged: keep retrying, don't die
                    self._log(f"send to pager {p.pager} failed: {e}")
            with self.lock:
                active = [l for l in self.locates.values() if l["state"] in ("paging", "searching")]
            for loc in active:
                try:
                    if now - loc["started"] > self.LOCATE_SECS:
                        self.stop_find(loc["target"], "timeout")
                    elif now - loc["last_sent"] > self.LOCATE_RESEND:
                        self._send_locate(loc)
                except Exception as e:
                    self._log(f"find pager {loc['target']}: send failed: {e}")

    def _retry(self, p: "OpenPage", now: float):
        if p.delivered_at is None:
            if now - p.last_send < RX_ACK_TIMEOUT:
                return
            if p.sends < MAX_SENDS:
                self._send_page(p)
                return
            if not p.undeliverable:
                p.undeliverable = True
                self._log(f"NOT DELIVERED  pager {p.pager} after {p.sends} tries "
                          f"- out of range, off, or dead battery")
                self.ev("page_not_delivered", p, tries=p.sends)
            if now - p.last_send >= REPAGE_EVERY:
                self._send_page(p)
        else:
            if now - p.last_send >= REPAGE_EVERY:
                self._send_page(p)
            if not p.escalated and now - p.created >= ESCALATE_AFTER:
                p.escalated = True
                self._log(f"NO RESPONSE  pager {p.pager} delivered but not "
                          f"acknowledged after {ESCALATE_AFTER}s - send a runner")
                self.ev("page_no_response", p, seconds=int(now - p.created))

    # ---------------------------------------------------------------- views

    def snapshot_pages(self, room: str | None = None, limit: int = 30) -> list[dict]:
        with self.lock:
            items = [p for p in self.history if room is None or p.room == room]
            out = []
            for p in items[:limit]:
                if p.group and p.group in self.groups:
                    d = group_dict(self.groups[p.group])
                    t = self.find_groups.get(p.group)
                    if t is not None:
                        d["find"] = t
                        d["locate"] = self.locate_info(t)
                else:
                    d = p.to_dict()
                    d["locate"] = self.locate_info(p.pager, p.created)
                out.append(d)
            return out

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
            elif cmd == "guard" and len(args) == 2:
                hub.assign(int(args[0]), f"SECURITY - {args[1]}", role="security", staff=args[1])
            elif cmd == "find" and len(args) == 1:
                hub.start_find(int(args[0]))
            elif cmd == "unfind" and len(args) == 1:
                hub.stop_find(int(args[0]), "stopped")
            elif cmd in ("security", "secalert"):
                kind = fp.KIND_SECURITY if cmd == "security" else fp.KIND_SECURITY_EMERGENCY
                text = " ".join(args) or actions(hub.cfg)["security" if cmd == "security" else "security_emergency"]["text"]
                hub.page_security(text, kind)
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
                print("  commands: page | urgent | clothes | message | assign | clear | assigned | guard | security | secalert | find | unfind | cancel | pagers | freq | raw | quit")
        except ValueError as e:
            print(f"  {e}")


def main():
    ap = argparse.ArgumentParser(description="PageForce hub (FORCE protocol)")
    ap.add_argument("port", nargs="?", help="hub modem serial port (optional: found automatically)")
    ap.add_argument("command", nargs="*", help='one-shot: page <id> "<text>"')
    ap.add_argument("--config", default=str(paths.DATA / "config.json"))
    ap.add_argument("--no-web", action="store_true", help="don't start the phone web app")
    ap.add_argument("--raw", action="store_true", help="print every frame")
    ap.add_argument("--station-only", action="store_true", help=argparse.SUPPRESS)  # old; no longer needed
    ap.add_argument("--no-browser", action="store_true", help="don't open the hub station page")
    a = ap.parse_args()

    cfg = load_config(pathlib.Path(a.config))
    cfg["_path"] = a.config                  # Settings saves back here
    hub = Hub(a.port, cfg, modem_cls=NullModem if a.station_only else None)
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
