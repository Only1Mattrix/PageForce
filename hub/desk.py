"""Pager desk: which pager is with which family.

The desk runs at http://localhost:8080/station/desk on the check-in laptop.
A volunteer enters the family, then identifies a free pager one of three ways:

  * scans the QR code on the pager's screen with the laptop webcam,
  * scans it with a USB/Bluetooth barcode scanner set to serial (COM port) mode
    (config "scanner_port"), which reaches the hub directly so it never types
    into Planning Center's window, or
  * types the big number shown next to the QR code.

Assignments are saved to assignments.json so a hub restart mid-service
doesn't lose them. Pagers report whether they're showing a family in every
STATUS, so the hub confirms each assignment and repairs any that a pager
missed (see Hub._reconcile).
"""
from __future__ import annotations

import json
import pathlib
import re
import threading
import time

import force_proto as fp

HERE = pathlib.Path(__file__).resolve().parent
ASSIGNMENTS_PATH = HERE / "assignments.json"

LABEL_MAX = 40          # what fits on the pager's idle screen in two lines
NAME_MAX = 24

_TOKEN = re.compile(r"^\s*(?:PF:)?0*(\d{1,4})\s*$", re.IGNORECASE)


def parse_token(code: str) -> int | None:
    """'PF:0012' from a pager's QR code, or a typed '12' -> 12. None if not a pager."""
    m = _TOKEN.match(str(code or ""))
    if not m:
        return None
    n = int(m.group(1))
    return n if fp.is_pager(n) else None


def clean(text, limit: int) -> str:
    """Printable ASCII only (the pager's fonts), collapsed spaces, trimmed."""
    text = "".join(c if 32 <= ord(c) < 127 else " " for c in str(text or ""))
    return " ".join(text.split())[:limit]


def make_label(family: str, children: list[dict]) -> str:
    """'Smith - Emma, Noah', trimmed to fit the pager screen."""
    names = ", ".join(c["name"] for c in children if c.get("name"))
    label = " - ".join(s for s in (family, names) if s)
    if len(label) > LABEL_MAX:
        label = label[: LABEL_MAX - 3].rstrip(" ,-") + "..."
    return label


class Assignments:
    """pager number -> {pager, label, family, children[{name, room}], assigned_at,
    confirmed, source}, plus role "security" and staff (name) for a security
    staff pager. Thread safety comes from the hub's lock."""

    def __init__(self, path: pathlib.Path | None = None):
        self.path = path or ASSIGNMENTS_PATH
        self.items: dict[int, dict] = {}
        try:
            data = json.loads(self.path.read_text("utf-8"))
            for a in data.get("assignments", []):
                a["confirmed"] = False          # re-confirmed by the pager's next STATUS
                self.items[int(a["pager"])] = a
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as e:
            print(f"assignments.json unreadable ({e}); starting with none")

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"assignments": list(self.items.values())}, indent=1), "utf-8")
        tmp.replace(self.path)

    def get(self, pager: int) -> dict | None:
        return self.items.get(pager)

    def set(self, rec: dict):
        self.items[rec["pager"]] = rec
        self.save()

    def remove(self, pager: int) -> dict | None:
        rec = self.items.pop(pager, None)
        if rec is not None:
            self.save()
        return rec

    def all(self) -> list[dict]:
        return sorted(self.items.values(), key=lambda a: a.get("assigned_at", 0), reverse=True)

    def in_room(self, room: str) -> list[dict]:
        """Children in one room with their pager, for the teacher app."""
        out = []
        for a in self.items.values():
            for c in a.get("children", []):
                if c.get("room") == room and c.get("name"):
                    out.append({"pager": a["pager"], "child": c["name"], "family": a.get("family", "")})
        return sorted(out, key=lambda r: r["child"].lower())


class Desk:
    """Scan events from the webcam, the hardware scanner and typed numbers, so
    the desk page can react to any of them the same way."""

    def __init__(self, hub, cfg: dict):
        self.hub = hub
        self.cfg = cfg
        self.lock = threading.Lock()
        self.scan_seq = 0
        self.last_scan: dict | None = None
        self.scanner = None
        port = cfg.get("scanner_port")
        if port:
            self.scanner = Scanner(port, self.record_scan, hub._log)

    def rooms(self) -> list[str]:
        return self.cfg.get("desk_rooms") or self.cfg.get("rooms", [])

    def record_scan(self, code: str, source: str = "scanner") -> dict:
        pager = parse_token(code)
        with self.lock:
            self.scan_seq += 1
            self.last_scan = {"seq": self.scan_seq, "at": time.time(), "source": source,
                              "code": clean(code, 32), "pager": pager}
            ev = dict(self.last_scan)
        if pager is None:
            self.hub._log(f"desk: scanned {ev['code']!r} - not a PageForce pager")
        return ev

    def state(self) -> dict:
        with self.hub.lock:
            assignments = self.hub.assignments.all()
            status = {a: dict(s) for a, s in self.hub.status.items()}
            for a in assignments:
                a["locate"] = self.hub.locate_info(a["pager"], a.get("assigned_at", 0))
        now = time.time()
        for a in assignments:
            s = status.get(a["pager"])
            a["last_heard_s"] = int(now - s["heard"]) if s else None
            a["batt_mv"] = s.get("batt_mv") if s else None
        with self.lock:
            scan = dict(self.last_scan) if self.last_scan else None
        return {
            "now": now, "rooms": self.rooms(), "assignments": assignments, "scan": scan,
            "scanner": None if not self.scanner else
                       {"port": self.scanner.port, "connected": self.scanner.connected},
        }

    def assign(self, body: dict) -> dict:
        pager = parse_token(str(body.get("pager", "")))
        if pager is None:
            raise ValueError("Scan a pager or type its number (1-3839)")
        current = self.hub.assignments.get(pager)
        if current and not body.get("replace"):
            raise ValueError(f"Pager {pager:02d} is already with {current['label']}. "
                             "Return it first, or pick another pager.")
        if body.get("role") == "security":
            # A security staff pager: gets every Call Security / Security Emergency
            name = clean(body.get("staff", ""), 16)
            if not name:
                raise ValueError("Type the security person's name")
            return self.hub.assign(pager, f"SECURITY - {name}", role="security", staff=name,
                                   source="desk")
        family = clean(body.get("family", ""), NAME_MAX)
        rooms = self.rooms()
        children = []
        for c in body.get("children") or []:
            name = clean((c or {}).get("name", ""), NAME_MAX)
            room = clean((c or {}).get("room", ""), NAME_MAX)
            if not name:
                continue
            if rooms and room not in rooms:
                raise ValueError(f"Pick a room for {name}")
            children.append({"name": name, "room": room})
        if not children:
            raise ValueError("Add at least one child")
        return self.hub.assign(pager, make_label(family, children),
                               family=family, children=children, source="desk")

    def release(self, pager_code) -> dict | None:
        pager = parse_token(str(pager_code))
        if pager is None:
            raise ValueError("Not a pager number")
        return self.hub.clear(pager)

    def release_all(self) -> int:
        pagers = [a["pager"] for a in self.hub.assignments.all()]
        threading.Thread(target=lambda: [self.hub.clear(p) for p in pagers], daemon=True).start()
        return len(pagers)


class Scanner:
    """A barcode scanner in USB/Bluetooth serial mode: each scan arrives as a
    line on its COM port. Reconnects if it's unplugged."""

    def __init__(self, port: str, on_scan, on_log):
        self.port = port
        self.on_scan = on_scan
        self.on_log = on_log
        self.connected = False
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import serial
        warned = False
        while True:
            try:
                with serial.Serial(self.port, 9600, timeout=1) as ser:
                    self.connected = True
                    warned = False
                    self.on_log(f"barcode scanner connected on {self.port}")
                    buf = b""
                    while True:
                        chunk = ser.read(64)
                        if not chunk:
                            continue
                        buf += chunk
                        while re.search(rb"[\r\n]", buf):
                            line, buf = re.split(rb"[\r\n]", buf, maxsplit=1)
                            code = line.decode("ascii", "replace").strip()
                            if code:
                                self.on_scan(code, "scanner")
            except Exception as e:  # unplugged, wrong port, busy
                if self.connected or not warned:
                    self.on_log(f"barcode scanner on {self.port} unavailable ({e}); retrying")
                    warned = True
                self.connected = False
                time.sleep(5)
