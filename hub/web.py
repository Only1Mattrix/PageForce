"""PageForce teacher web app: lets teachers page parents from their phones.

Started by hub.py. Serves one page (web/index.html) and a small JSON API on
the church network. Staff sign in with the shared staff PIN from
config.json; parents are on the same Wi-Fi, so every API call needs a
signed-in session.

Python standard library only (no Flask), so the hub PC needs nothing extra.
"""
from __future__ import annotations

import http.cookies
import json
import pathlib
import secrets
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import force_proto as fp

import paths

HERE = paths.HERE
INDEX = HERE / "web" / "index.html"
STATION = HERE / "web" / "station.html"
ASSETS = HERE / "web" / "assets"
ASSET_TYPES = {".woff2": "font/woff2", ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon",
               ".txt": "text/plain; charset=utf-8", ".css": "text/css; charset=utf-8",
               ".webmanifest": "application/manifest+json", ".js": "text/javascript; charset=utf-8"}
SIGN = HERE / "web" / "sign.html"
DESK = HERE / "web" / "desk.html"
LOCAL_IPS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}

SESSION_HOURS = 12
MAX_BAD_PINS = 5            # per client IP ...
LOCKOUT_SECONDS = 60        # ... then locked out this long


def teacher_url(cfg: dict) -> str:
    """Address teachers' phones should open. config.json `public_url` wins;
    otherwise this PC's LAN address."""
    if cfg.get("public_url"):
        return str(cfg["public_url"]).rstrip("/")
    port = int(cfg.get("web_port", 8080))
    addrs = lan_addresses()
    return f"http://{addrs[0] if addrs else 'localhost'}:{port}"


def qr_svg(text: str, scale: int = 8) -> str | None:
    try:
        import segno
    except ImportError:
        return None
    # omitsize: viewBox instead of fixed width/height, so CSS can scale it
    return segno.make(text, error="m").svg_inline(scale=scale, border=2, dark="#000", light="#fff", omitsize=True)


def print_terminal_qr(text: str):
    try:
        import segno
        segno.make(text, error="m").terminal(compact=True)
    except Exception:            # missing segno, or a console without Unicode block characters
        pass


UNSET_PINS = ("", "1234", "change-me")


def pin_is_set(cfg: dict) -> bool:
    return str(cfg.get("staff_pin", "")) not in UNSET_PINS


def admin_pin_is_set(cfg: dict) -> bool:
    return len(str(cfg.get("admin_pin", ""))) >= 6


def save_config(cfg: dict, path: pathlib.Path):
    """Write config.json atomically (keys starting with _ are runtime-only)."""
    data = {k: v for k, v in cfg.items() if not k.startswith("_")}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    tmp.replace(path)


class WebApp:
    def __init__(self, hub, cfg: dict, station=None):
        self.hub = hub
        self.cfg = cfg
        self.station = station
        import desk
        self.desk = desk.Desk(hub, cfg)
        self.sessions: dict[str, float] = {}           # token -> expiry
        self.bad_pins: dict[str, list[float]] = {}     # ip -> failure times
        self.bad_admin: list[float] = []               # wrong admin PINs (station only)
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- auth

    def login(self, ip: str, pin: str) -> str | None:
        now = time.time()
        with self.lock:
            fails = [t for t in self.bad_pins.get(ip, []) if now - t < LOCKOUT_SECONDS]
            self.bad_pins[ip] = fails
            if len(fails) >= MAX_BAD_PINS:
                return None
            if not pin_is_set(self.cfg):
                return None                    # no logins until a PIN is set in Settings
            if not secrets.compare_digest(str(pin), str(self.cfg["staff_pin"])):
                fails.append(now)
                if len(fails) == MAX_BAD_PINS:
                    self.hub.ev("pin_locked", actor=ip, attempts=len(fails))
                return None
            token = secrets.token_urlsafe(24)
            self.sessions[token] = now + SESSION_HOURS * 3600
        self.hub.ev("teacher_signin", actor=ip)
        return token

    # ---------------------------------------------------------------- settings

    def settings(self) -> dict:
        import hub as hub_mod
        from serial.tools import list_ports
        acts = hub_mod.actions(self.cfg)
        return {
            "pin_set": pin_is_set(self.cfg),
            "admin_pin_set": admin_pin_is_set(self.cfg),
            "name_retention_days": int(self.cfg.get("name_retention_days", 90)),
            "rooms": self.cfg.get("rooms", []),
            "desk_rooms": self.cfg.get("desk_rooms", []),
            "actions": {k: {"label": a.get("label", ""), "text": a.get("text", ""),
                            "choices": a.get("choices", [])} for k, a in acts.items()},
            "scanner_port": self.cfg.get("scanner_port", ""),
            "frequency_mhz": self.cfg.get("frequency_mhz"),
            "web_port": self.cfg.get("web_port", 8080),
            # other COM ports (a barcode scanner isn't an Espressif board)
            "serial_ports": [{"port": p.device, "description": p.description or ""}
                             for p in list_ports.comports() if p.vid != 0x303A],
        }

    def save_settings(self, body: dict) -> dict:
        """Settings from the hub station. Applied at once, and saved to config.json."""
        cfg = self.cfg
        new = {}
        if "pin" in body and str(body["pin"]).strip():
            pin = str(body["pin"]).strip()
            if not pin.isdigit() or not 4 <= len(pin) <= 8:
                raise ValueError("The staff PIN must be 4 to 8 digits")
            if pin in UNSET_PINS:
                raise ValueError("Pick a PIN that isn't 1234")
            new["staff_pin"] = pin
        if "admin_pin" in body and str(body["admin_pin"]).strip():
            apin = str(body["admin_pin"]).strip()
            if admin_pin_is_set(cfg) and not self.admin_ok(str(body.get("admin_pin_current", ""))):
                raise ValueError("Enter the current admin PIN to change it")
            if not apin.isdigit() or not 6 <= len(apin) <= 12:
                raise ValueError("The admin PIN must be 6 to 12 digits")
            if apin == new.get("staff_pin", str(cfg.get("staff_pin", ""))):
                raise ValueError("The admin PIN must be different from the staff PIN")
            new["admin_pin"] = apin
        if "church_name" in body:
            new["church_name"] = self.clean(body["church_name"], 80)
        if "rooms" in body:
            rooms = []
            for r in body["rooms"]:
                r = self.clean(r, 24)
                if r and r not in rooms:
                    rooms.append(r)
            if not rooms:
                raise ValueError("Add at least one room")
            new["rooms"] = rooms
        rooms = new.get("rooms", cfg.get("rooms", []))
        if "desk_rooms" in body:
            new["desk_rooms"] = [r for r in body["desk_rooms"] if r in rooms]
        if "actions" in body:
            import hub as hub_mod
            acts = {k: dict(v) for k, v in hub_mod.actions(cfg).items()}
            for kind, a in (body["actions"] or {}).items():
                if kind not in acts:
                    continue
                label = self.clean(a.get("label", ""), 24)
                text = self.clean(a.get("text", ""), 48)
                if not label or (not text and kind != "general"):   # General's message is the teacher's pick
                    raise ValueError(f"Each page type needs a button name and a message ({acts[kind]['label']})")
                acts[kind].update(label=label, text=text if kind != "general" else acts[kind].get("text", ""))
                if kind == "general" and "choices" in a:
                    acts[kind]["choices"] = [c for c in (self.clean(c, 48) for c in a["choices"]) if c][:12]
            new["actions"] = acts
        if "scanner_port" in body:
            new["scanner_port"] = self.clean(body["scanner_port"], 32)
        restart = "scanner_port" in new and new["scanner_port"] != cfg.get("scanner_port", "")
        cfg.update(new)
        cfg.pop("messages", None)              # old-style list, replaced by actions
        path = cfg.get("_path")
        if path:
            save_config(cfg, pathlib.Path(path))
        if "staff_pin" in new:
            with self.lock:
                self.sessions.clear()          # a new PIN signs everyone out
            self.hub._log("staff PIN changed in Settings; teachers sign in again")
        else:
            self.hub._log("settings saved")
        changed = sorted(("admin PIN" if k == "admin_pin" else "staff PIN" if k == "staff_pin"
                          else "church name" if k == "church_name" else k) for k in new)
        if changed:
            self.hub.ev("settings_changed", actor="hub station", what=changed)
        return {"ok": True, "restart_needed": restart, **self.settings()}

    # ---------------------------------------------------------------- reports

    def admin_ok(self, pin: str) -> bool:
        """The admin PIN opens the sealed audit log. Five wrong tries lock it for 5 minutes."""
        now = time.time()
        with self.lock:
            self.bad_admin = [t for t in self.bad_admin if now - t < 300]
            if len(self.bad_admin) >= MAX_BAD_PINS or not admin_pin_is_set(self.cfg):
                return False
            if secrets.compare_digest(str(pin), str(self.cfg["admin_pin"])):
                return True
            self.bad_admin.append(now)
            locked = len(self.bad_admin) == MAX_BAD_PINS
        if locked:
            self.hub.ev("pin_locked", actor="hub station (admin PIN)", attempts=MAX_BAD_PINS)
        return False

    def reports_meta(self) -> dict:
        import events as ev_mod
        import reports
        return {"presets": reports.PRESETS, "types": ev_mod.TYPES, "groups": ev_mod.GROUPS,
                "church_name": self.cfg.get("church_name", ""), "rooms": self.cfg.get("rooms", []),
                "retention_days": int(self.cfg.get("name_retention_days", 90)),
                "admin_pin_set": admin_pin_is_set(self.cfg)}

    def report_subjects(self, start: str, end: str) -> dict:
        """Children, families and pagers seen in the period, for the subject picker."""
        import reports
        t0, t1 = reports.day_range(start, end)
        kids, fams, pagers = set(), set(), set()
        for e in self.hub.events.query(since=t0, until=t1, limit=20000):
            for n in (e.get("child") or "").split(", "):
                if n:
                    kids.add(n)
            if e.get("family"):
                fams.add(e["family"])
            if e.get("pager") is not None:
                pagers.add(e["pager"])
        return {"children": sorted(kids), "families": sorted(fams), "pagers": sorted(pagers)}

    def build_report(self, body: dict) -> dict:
        import reports
        rid = str(body.get("report") or "service_summary")
        if rid not in reports.PRESETS:
            raise ValueError("Unknown report")
        start, end = str(body.get("start") or ""), str(body.get("end") or "")
        try:
            t0, t1 = reports.day_range(start, end)
        except ValueError:
            raise ValueError("Pick a valid date")
        subject = self.clean(str(body.get("subject") or ""), 60)
        pager = body.get("pager")
        pager = int(pager) if str(pager or "").strip().isdigit() else None
        if rid == "incident" and not subject and pager is None:
            raise ValueError("Choose a child, family or pager for the incident report")
        room = self.clean(str(body.get("room") or ""), 24)
        types = [t for t in (body.get("types") or []) if isinstance(t, str)]
        evs = self.hub.events.query(since=t0, until=t1, q=subject, pager=pager, room=room)
        church = self.clean(str(body.get("church") if body.get("church") is not None
                                else self.cfg.get("church_name", "")), 80)
        return reports.build(rid, evs, start=start, end=end, subject=subject, pager=pager, types=types,
                             church=church, retention_days=int(self.cfg.get("name_retention_days", 90)))

    def report_pdf(self, body: dict) -> tuple[bytes, str]:
        import reports
        r = self.build_report(body)
        if r["church"] != self.cfg.get("church_name", ""):
            self.save_settings({"church_name": r["church"]})       # remember the name for next time
        data, fp_ = reports.pdf(r, seal=self.hub.events.audit.head)
        self.hub.ev("report_exported", actor="hub station", report=r["title"], period=r["period"],
                    subject=r["subject"] or None, fingerprint=fp_)
        return data, reports.filename(r)

    def audit_status(self) -> dict:
        v = self.hub.events.audit.verify()
        return {**v, "seq": self.hub.events.audit.seq}

    def audit_entries(self, start: str, end: str, limit: int = 500) -> dict:
        import events as ev_mod
        import reports
        t0, t1 = reports.day_range(start, end)
        rows = self.hub.events.audit.entries(t0, t1)
        for r in rows:
            r["label"] = ev_mod.TYPES.get(r.get("type"), r.get("type"))
            r["what"] = reports.describe(r)
        return {"total": len(rows), "entries": rows[-limit:]}

    def audit_package(self, start: str, end: str) -> tuple[bytes, str]:
        import audit_export
        church = self.cfg.get("church_name", "")
        data, name, head = audit_export.package(self.hub.events.audit, start, end, church)
        self.hub.ev("audit_exported", actor="hub station", start=start, end=end, seal=head)
        return data, name

    def locked_out(self, ip: str) -> bool:
        now = time.time()
        with self.lock:
            return len([t for t in self.bad_pins.get(ip, []) if now - t < LOCKOUT_SECONDS]) >= MAX_BAD_PINS

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self.lock:
            exp = self.sessions.get(token)
            if exp and exp > time.time():
                return True
            self.sessions.pop(token, None)
            return False

    def logout(self, token: str | None):
        with self.lock:
            self.sessions.pop(token or "", None)

    # ---------------------------------------------------------------- actions

    @staticmethod
    def clean(text: str, limit: int) -> str:
        """Printable ASCII only (the pager's fonts), collapsed spaces, trimmed."""
        text = "".join(c if 32 <= ord(c) < 127 else " " for c in str(text))
        return " ".join(text.split())[:limit]

    @staticmethod
    def compose(child: str, room: str, message: str) -> str:
        """'Emma - Toddlers - Please come to the classroom', trimmed to fit."""
        parts = [s.strip() for s in (child, room, message) if s and s.strip()]
        text = " - ".join(parts)
        return text[: fp.MAX_TEXT]

    def send_page(self, body: dict, ip: str) -> dict:
        kind = str(body.get("kind", ""))
        if kind in ("security", "security_emergency"):
            return self.send_security(body, ip, kind)
        try:
            pager = int(body.get("pager", 0))
        except (TypeError, ValueError):
            raise ValueError("Pager number must be a number")
        if not fp.is_pager(pager):
            raise ValueError("Pager number must be 1-3839")
        import hub as hub_mod
        acts = hub_mod.actions(self.cfg)
        kind = str(body.get("kind", ""))
        if kind not in acts:
            raise ValueError("Pick what kind of page to send")
        # An emergency is sent only after the teacher holds the Send button
        # (the app sets held=true), so a stray tap can't panic a parent.
        if kind == "emergency" and body.get("held") is not True:
            raise ValueError("Hold the button for 2 seconds to send an emergency page")
        if kind == "general":
            message = self.clean(body.get("message", ""), 48)
            allowed = acts["general"].get("choices", [])
            if not message:
                raise ValueError("Pick or type a message")
            if message not in allowed and not acts["general"].get("allow_custom", True):
                raise ValueError("Pick one of the listed messages")
        else:
            message = acts[kind]["text"]
        rooms = self.cfg.get("rooms", [])
        room = self.clean(body.get("room", ""), 24)
        if rooms and room not in rooms:
            raise ValueError("Pick your room")
        child = self.clean(body.get("child", ""), 24)
        text = self.compose(child, room, message)
        p = self.hub.page(pager, text, fp.KINDS[kind],
                          room=room, child=child, sender=f"{room or 'web'} @ {ip}")
        return p.to_dict()

    def send_security(self, body: dict, ip: str, kind: str) -> dict:
        """Call Security / Security Emergency: every security pager, no pager number."""
        import hub as hub_mod
        acts = hub_mod.actions(self.cfg)
        if kind == "security_emergency" and body.get("held") is not True:
            raise ValueError("Hold the button for 2 seconds to send a security emergency")
        rooms = self.cfg.get("rooms", [])
        room = self.clean(body.get("room", ""), 24)
        if rooms and room not in rooms:
            raise ValueError("Pick your room")
        text = self.compose("", room, acts[kind]["text"])
        members = self.hub.page_security(text, fp.KINDS[kind], room=room,
                                         sender=f"{room or 'web'} @ {ip}")
        with self.hub.lock:
            return hub_mod.group_dict(members)


def make_handler(app: WebApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PageForce"

        def log_message(self, fmt, *args):     # keep the console quiet
            pass

        # -------------------------------------------------------- helpers

        @property
        def ip(self) -> str:
            return self.client_address[0]

        def _token(self) -> str | None:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            return c["pf_session"].value if "pf_session" in c else None

        def _json(self, code: int, obj, cookie: str | None = None):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            if cookie is not None:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("expected JSON")       # also blocks simple cross-site form posts
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n > 4096:
                raise ValueError("request too large")
            return json.loads(self.rfile.read(n) or b"{}")

        def _local(self) -> bool:
            """Station pages and flashing are only for someone at the hub PC."""
            if self.ip in LOCAL_IPS:
                return True
            self._json(HTTPStatus.FORBIDDEN, {"error": "Only available on the hub PC"})
            return False

        def _download(self, data: bytes, ctype: str, filename: str):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _file(self, path: pathlib.Path, ctype: str = "text/html; charset=utf-8", cache: str = "no-store"):
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authed(self) -> bool:
            if app.valid(self._token()):
                return True
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in"})
            return False

        # -------------------------------------------------------- routes

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._file(INDEX)
            elif path.startswith("/assets/"):
                # Brand fonts, logo and icons; public, since the sign-in page uses them
                name = path[len("/assets/"):]
                target = (ASSETS / name).resolve()
                if (ASSETS.resolve() in target.parents and target.is_file()
                        and target.suffix in ASSET_TYPES):
                    self._file(target, ASSET_TYPES[target.suffix], "public, max-age=86400")
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            elif path == "/favicon.ico":
                self._file(ASSETS / "favicon.ico", "image/x-icon", "public, max-age=86400")
            elif path.startswith("/station"):
                if self._local():
                    self._station_get(path)
            elif path == "/api/session":
                self._json(HTTPStatus.OK, {"signed_in": app.valid(self._token())})
            elif path == "/api/config":
                if self._authed():
                    import hub as hub_mod
                    self._json(HTTPStatus.OK, {"rooms": app.cfg.get("rooms", []),
                                               "actions": hub_mod.actions(app.cfg)})
            elif path == "/api/pages":
                if self._authed():
                    from urllib.parse import parse_qs, urlparse
                    room = parse_qs(urlparse(self.path).query).get("room", [None])[0]
                    radio = app.hub.radio_state()
                    self._json(HTTPStatus.OK, {"now": time.time(), "radio_ok": bool(radio["connected"]),
                                               "radio_paused": bool(radio.get("paused")),
                                               "pages": app.hub.snapshot_pages(room or None)})
            elif path == "/api/roster":
                # Children in the teacher's room with their pager, from the pager desk
                if self._authed():
                    from urllib.parse import parse_qs, urlparse
                    room = parse_qs(urlparse(self.path).query).get("room", [""])[0]
                    with app.hub.lock:
                        roster = app.hub.assignments.in_room(room)
                    self._json(HTTPStatus.OK, {"roster": roster, "security": app.hub.security_on_duty()})
            elif path == "/api/nodes":
                if self._authed():
                    with app.hub.lock:
                        nodes = [{"name": fp.node_name(a), "addr": a, **s}
                                 for a, s in sorted(app.hub.status.items())]
                    self._json(HTTPStatus.OK, {"now": time.time(), "nodes": nodes})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        # -------------------------------------------------------- station (hub PC only)

        def _station_get(self, path: str):
            from urllib.parse import parse_qs, urlparse
            q = parse_qs(urlparse(self.path).query)
            st = app.station
            if path in ("/station", "/station/"):
                return self._file(STATION)
            if path == "/station/sign":
                return self._file(SIGN)
            if path == "/station/desk":
                return self._file(DESK)
            if path == "/station/api/desk":
                return self._json(HTTPStatus.OK, app.desk.state())
            if path == "/station/api/settings":
                return self._json(HTTPStatus.OK, app.settings())
            if path == "/station/api/reports":
                return self._json(HTTPStatus.OK, app.reports_meta())
            if path == "/station/api/reports/subjects":
                try:
                    return self._json(HTTPStatus.OK, app.report_subjects(q.get("start", [""])[0], q.get("end", [""])[0]))
                except ValueError:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Pick a valid date"})
            if path == "/station/api/log":
                return self._json(HTTPStatus.OK, {"log": [{"t": t, "msg": m} for t, m in list(app.hub.logbuf)[-200:]]})
            if path == "/station/api/overview":
                url = teacher_url(app.cfg)
                with app.hub.lock:
                    nodes = [{"name": fp.node_name(a), "addr": a, **s}
                             for a, s in sorted(app.hub.status.items())]
                return self._json(HTTPStatus.OK, {
                    "now": time.time(), "teacher_url": url, "qr_svg": qr_svg(url),
                    "modem": app.hub.radio_state(),
                    "frequency_mhz": app.cfg.get("frequency_mhz"),
                    "pages": app.hub.snapshot_pages(limit=40), "nodes": nodes,
                    "rooms": app.cfg.get("rooms", []), "pin_set": pin_is_set(app.cfg),
                })
            if st is None:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Setup station unavailable"})
            if path == "/station/api/devices":
                devices = st.scan(force=q.get("force", ["0"])[0] == "1")
                for d in devices:
                    info = d.get("info") or {}
                    role = info.get("role") or "pager"
                    d["suggested_role"] = role
                    d["suggested_id"] = st.suggest_id(role, info.get("mac")) if role != "modem" else None
                return self._json(HTTPStatus.OK, {"devices": devices})
            if path == "/station/api/firmware":
                import station as station_mod
                return self._json(HTTPStatus.OK, {"firmware": station_mod.list_firmware(),
                                                  "registry": st.registry.all()})
            if path == "/station/api/suggest":
                role = q.get("role", ["pager"])[0]
                return self._json(HTTPStatus.OK, {"id": st.suggest_id(role, q.get("mac", [None])[0])})
            if path == "/station/api/job":
                job = st.jobs.get(q.get("id", [""])[0])
                if not job:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "no such job"})
                return self._json(HTTPStatus.OK, job.to_dict())
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _station_post(self, path: str, body: dict):
            if path == "/station/api/settings":
                try:
                    return self._json(HTTPStatus.OK, app.save_settings(body))
                except ValueError as e:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            if path.startswith("/station/api/desk/"):
                return self._desk_post(path[len("/station/api/desk/"):], body)
            if path.startswith("/station/api/reports/") or path.startswith("/station/api/audit/"):
                return self._report_post(path, body)
            import station as station_mod
            st = app.station
            if st is None:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Setup station unavailable"})
            if path == "/station/api/job":
                try:
                    want = body.get("id")
                    job = st.start_job(str(body.get("port", "")), str(body.get("action", "")),
                                       body.get("env") or None, str(body.get("role", "")),
                                       int(want) if want not in (None, "") else None)
                except (station_mod.StationError, ValueError) as e:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return self._json(HTTPStatus.OK, job.to_dict())
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _report_post(self, path: str, body: dict):
            try:
                if path == "/station/api/reports/preview":
                    return self._json(HTTPStatus.OK, app.build_report(body))
                if path == "/station/api/reports/pdf":
                    data, name = app.report_pdf(body)
                    return self._download(data, "application/pdf", name)
                if path == "/station/api/reports/church":
                    app.save_settings({"church_name": str(body.get("church_name", ""))})
                    return self._json(HTTPStatus.OK, {"ok": True, "church_name": app.cfg.get("church_name", "")})
                # ---- sealed audit log: every call needs the admin PIN
                if not admin_pin_is_set(app.cfg):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Set an admin PIN in Settings first",
                                                             "need_setup": True})
                if not app.admin_ok(str(body.get("admin_pin", ""))):
                    return self._json(HTTPStatus.UNAUTHORIZED,
                                      {"error": "Wrong admin PIN (5 wrong tries locks it for 5 minutes)"})
                if path == "/station/api/audit/status":
                    return self._json(HTTPStatus.OK, app.audit_status())
                if path == "/station/api/audit/entries":
                    return self._json(HTTPStatus.OK, app.audit_entries(str(body.get("start", "")),
                                                                       str(body.get("end", ""))))
                if path == "/station/api/audit/export":
                    data, name = app.audit_package(str(body.get("start", "")), str(body.get("end", "")))
                    return self._download(data, "application/zip", name)
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _desk_post(self, action: str, body: dict):
            import desk as desk_mod
            d = app.desk
            try:
                if action == "scan":
                    return self._json(HTTPStatus.OK, d.record_scan(str(body.get("code", "")),
                                                                   str(body.get("source", "desk"))[:12]))
                if action == "assign":
                    return self._json(HTTPStatus.OK, d.assign(body))
                if action == "return":
                    rec = d.release(body.get("pager", ""))
                    return self._json(HTTPStatus.OK, {"ok": True, "was": rec})
                if action == "return_all":
                    return self._json(HTTPStatus.OK, {"ok": True, "count": d.release_all()})
                if action in ("find", "find_stop"):
                    # A lost pager: ask security to find it
                    pager = desk_mod.parse_token(str(body.get("pager", "")))
                    if pager is None:
                        raise ValueError("Not a pager number")
                    if action == "find":
                        return self._json(HTTPStatus.OK, app.hub.start_find(pager, sender="pager desk"))
                    return self._json(HTTPStatus.OK, app.hub.stop_find(pager, "stopped") or {})
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError) as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

            if path == "/api/login":
                if app.locked_out(self.ip):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS,
                                      {"error": "Too many wrong PINs - wait a minute"})
                token = app.login(self.ip, str(body.get("pin", "")))
                if not token:
                    if not pin_is_set(app.cfg):
                        return self._json(HTTPStatus.UNAUTHORIZED,
                                          {"error": "Paging isn't set up yet - set a staff PIN on the hub laptop"})
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Wrong PIN"})
                cookie = (f"pf_session={token}; HttpOnly; SameSite=Strict; Path=/; "
                          f"Max-Age={SESSION_HOURS * 3600}")
                return self._json(HTTPStatus.OK, {"ok": True}, cookie)

            if path.startswith("/station/"):
                if self._local():
                    self._station_post(path, body)
                return

            if path == "/api/logout":
                app.logout(self._token())
                return self._json(HTTPStatus.OK, {"ok": True},
                                  "pf_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict")

            if not self._authed():
                return
            try:
                if path == "/api/page":
                    return self._json(HTTPStatus.OK, app.send_page(body, self.ip))
                if path in ("/api/find", "/api/find_stop"):
                    # A teacher asks security to find a parent who isn't answering.
                    # Only for a pager this room has paged, so it can't track anyone else.
                    pager = int(body.get("pager", 0))
                    room = app.clean(body.get("room", ""), 24)
                    with app.hub.lock:
                        paged = any(p.pager == pager and p.room == room and not p.group
                                    for p in app.hub.history)
                    if not paged:
                        raise ValueError("You can only search for a pager your room has paged")
                    if path == "/api/find":
                        loc = app.hub.start_find(pager, room=room, sender=f"{room} @ {self.ip}")
                    else:
                        loc = app.hub.stop_find(pager, "stopped") or {}
                    return self._json(HTTPStatus.OK, loc)
                if path == "/api/cancel":
                    if body.get("group"):
                        ok = app.hub.cancel_group(str(body["group"]))
                    else:
                        ok = app.hub.cancel(int(body.get("pager", 0)), int(body.get("msg_id", 0)))
                    return self._json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT,
                                      {"ok": ok} if ok else {"error": "That page is no longer open"})
            except ValueError as e:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


def lan_addresses() -> list[str]:
    """Best guess at the addresses phones on the church Wi-Fi can reach."""
    addrs = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))          # no traffic sent; picks the LAN interface
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    return sorted(a for a in addrs if not a.startswith("127."))


def start(hub, cfg: dict, host: str = "0.0.0.0", station=None, open_browser: bool = True) -> ThreadingHTTPServer:
    if str(cfg.get("staff_pin", "")) in ("", "1234", "change-me"):
        hub._log("No staff PIN set yet - teachers can't sign in until you set one in the hub's Settings")
    app = WebApp(hub, cfg, station)
    port = int(cfg.get("web_port", 8080))
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    url = teacher_url(cfg)
    hub._log(f"teacher paging app: {url}  (scan the QR code)")
    print_terminal_qr(url)
    station_url = f"http://localhost:{port}/station"
    hub._log(f"hub station (this PC only): {station_url}")
    if open_browser:
        try:
            import webbrowser
            webbrowser.open(station_url)
        except Exception:
            pass
    return srv
