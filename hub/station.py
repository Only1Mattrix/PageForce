"""PageForce setup station: firmware store, USB flasher and device registry.

Plug a pager or repeater into the hub PC by USB and the station can:
  - identify it (role, firmware version, pager/repeater number, frequency),
  - flash the firmware for its role from hub/firmware/ (built by PlatformIO),
  - set its number and the site frequency, and
  - remember it in hub/devices.json, keyed by the chip's MAC address.

Firmware parts are written at their own offsets, so updating a device keeps
its saved number and frequency. Flashing uses esptool in-process (pip install
esptool); one flash runs at a time.
"""
from __future__ import annotations

import json
import pathlib
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import serial
from serial.tools import list_ports

import paths

HERE = paths.HERE
FIRMWARE_DIR = paths.FIRMWARE
REGISTRY_PATH = paths.DATA / "devices.json"

ESPRESSIF_VID = 0x303A
USB_JTAG_PID = 0x1001          # ESP32-S3 USB-Serial/JTAG: download mode, and HW-CDC apps (V4)

ROLE_LABEL = {"pager": "Pager", "repeater": "Repeater", "modem": "Hub modem"}


# ---------------------------------------------------------------- firmware store

def list_firmware() -> list[dict]:
    """Manifests from hub/firmware/<env>/manifest.json, newest builds first."""
    out = []
    for m in sorted(FIRMWARE_DIR.glob("*/manifest.json")):
        try:
            data = json.loads(m.read_text())
        except (OSError, ValueError):
            continue
        parts_ok = all((m.parent / p["file"]).is_file() for p in data.get("parts", []))
        data["available"] = parts_ok and bool(data.get("parts"))
        data["dir"] = str(m.parent)
        out.append(data)
    return out


def firmware_for(env_name: str) -> dict | None:
    for fw in list_firmware():
        if fw["env"] == env_name and fw["available"]:
            return fw
    return None


def expected_psram_mb(fw: dict) -> int | None:
    """V4 (ESP32-S3R2) has 2 MB PSRAM; V4-R8 and the E290 have 8 MB."""
    return {"heltec_v4": 2, "heltec_v4_r8": 8, "heltec_e290": 8}.get(fw.get("board_id"))


# ---------------------------------------------------------------- registry

class Registry:
    """hub/devices.json: every device the station has set up."""

    def __init__(self, path: pathlib.Path | None = None):
        self.path = path or REGISTRY_PATH
        self.lock = threading.Lock()
        try:
            self.devices: dict[str, dict] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.devices = {}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.devices, indent=2, sort_keys=True))
        tmp.replace(self.path)

    def get(self, mac: str | None) -> dict | None:
        return self.devices.get(mac) if mac else None

    def update(self, mac: str, **info):
        if not mac:
            return
        with self.lock:
            d = self.devices.setdefault(mac, {"mac": mac, "first_seen": time.time()})
            d.update(info, updated=time.time())
            self._save()

    def used_ids(self, role: str, except_mac: str | None = None) -> set[int]:
        return {d["id"] for m, d in self.devices.items()
                if d.get("role") == role and "id" in d and m != except_mac}

    def next_free_id(self, role: str, except_mac: str | None = None) -> int:
        used = self.used_ids(role, except_mac)
        n = 1
        while n in used:
            n += 1
        return n

    def release(self, role: str, id_: int, except_mac: str | None = None):
        """Free a number held by another device (it was reassigned)."""
        with self.lock:
            changed = False
            for m, d in self.devices.items():
                if d.get("role") == role and d.get("id") == id_ and m != except_mac:
                    d.pop("id", None)
                    changed = True
            if changed:
                self._save()

    def owner_of(self, role: str, id_: int, except_mac: str | None = None) -> str | None:
        for m, d in self.devices.items():
            if d.get("role") == role and d.get("id") == id_ and m != except_mac:
                return m
        return None

    def all(self) -> list[dict]:
        return sorted(self.devices.values(), key=lambda d: (d.get("role", ""), d.get("id", 0)))


# ---------------------------------------------------------------- serial helpers

INFO_RE = re.compile(r"^INFO (.*)$")


def parse_info(line: str) -> dict | None:
    m = INFO_RE.match(line.strip())
    if not m:
        return None
    info = {}
    for kv in m.group(1).split():
        if "=" in kv:
            k, v = kv.split("=", 1)
            info[k] = v
    for k in ("fw", "id", "batt"):
        if k in info:
            try:
                info[k] = int(info[k])
            except ValueError:
                pass
    if "freq" in info:
        try:
            info["freq"] = float(info["freq"])
        except ValueError:
            pass
    return info


def _usb_pid(device: str) -> int | None:
    for p in list_ports.comports():
        if p.device == device:
            return p.pid
    return None


def open_port(device: str, baud: int = 115200, timeout: float = 0.2) -> serial.Serial:
    """Open a board's USB serial port without resetting it.

    The two ESP32-S3 USB modes need different handling:
      * USB-Serial/JTAG (PID 0x1001, e.g. the Heltec V4): DTR/RTS drive the
        chip's reset and boot pins, so both stay low.
      * TinyUSB CDC (e.g. the Vision Master E290): the board drops everything it
        sends unless the PC raises DTR. Raising DTR alone is safe; the core
        only resets on a full DTR/RTS sequence (or the 1200-baud touch).
    """
    s = serial.Serial()
    s.port = device
    s.baudrate = baud
    s.timeout = timeout
    s.dtr = False
    s.rts = False
    s.open()
    if _usb_pid(device) not in (USB_JTAG_PID, None):
        try:
            s.dtr = True
        except OSError:      # not a real USB port (tests use pseudo-terminals)
            pass
    return s


def command(device: str, lines: list[str], wait: float = 2.5, until=None) -> list[str]:
    """Send console commands, collect replies until `until(line)` or timeout."""
    out = []
    with open_port(device) as s:
        time.sleep(0.15)
        s.reset_input_buffer()
        for ln in lines:
            s.write((ln + "\n").encode())
            time.sleep(0.15)
        end = time.time() + wait
        buf = b""
        while time.time() < end:
            buf += s.read(512)
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                text = raw.decode(errors="replace").strip()
                if text:
                    out.append(text)
                    if until and until(text):
                        return out
    return out


def identify(device: str, wait: float = 2.5) -> dict | None:
    """Ask the device for its INFO line. None if it isn't running PageForce."""
    # Pagers/repeaters answer `info`; the modem answers `INFO`. Both understand both.
    try:
        lines = command(device, ["", "info"], wait=wait, until=lambda l: l.startswith("INFO "))
    except serial.SerialException:
        raise
    for ln in lines:
        info = parse_info(ln)
        if info:
            return info
    return None


@dataclass
class PortInfo:
    device: str
    pid: int
    serial_number: str
    description: str

    @property
    def download_capable(self) -> bool:
        """True if esptool can reset it straight into download mode."""
        return self.pid == USB_JTAG_PID


def espressif_ports(exclude: set[str] = frozenset()) -> list[PortInfo]:
    ports = []
    for p in list_ports.comports():
        if p.vid == ESPRESSIF_VID and p.device not in exclude:
            ports.append(PortInfo(p.device, p.pid or 0, p.serial_number or "", p.description or ""))
    return sorted(ports, key=lambda p: p.device)


# ---------------------------------------------------------------- jobs

@dataclass
class Job:
    id: str
    port: str
    action: str                      # "flash" or "setup"
    env: str | None
    role: str
    want_id: int | None
    freq: float
    state: str = "running"           # running | done | failed
    step: str = "Starting"
    progress: float = 0.0            # 0-100
    log: list[str] = field(default_factory=list)
    result: dict | None = None
    error: str | None = None
    paused_link: bool = False        # the hub's radio was paused for this job
    started: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in
                ("id", "port", "action", "env", "role", "want_id", "freq", "state", "step",
                 "progress", "log", "result", "error", "started")}


class _EsptoolSink:
    """esptool's logger can only be installed once per process, so one
    instance is installed on first use and pointed at the current job."""

    _instance = None

    @classmethod
    def install(cls) -> "_EsptoolSink":
        if cls._instance is None:
            from esptool.logger import TemplateLogger, log

            sink = cls()

            class Capture(TemplateLogger):
                def print(self, *a, **k):
                    sink.text(" ".join(str(x) for x in a))

                def note(self, m): sink.text(f"Note: {m}")
                def warning(self, m): sink.text(f"Warning: {m}")
                def error(self, m): sink.text(f"Error: {m}")
                def stage(self, finish=False): pass
                def set_verbosity(self, v): pass

                def progress_bar(self, cur, total, prefix="", suffix="", bar_length=30):
                    sink.progress(cur, total)

            log.set_logger(Capture())
            cls._instance = sink
        return cls._instance

    def __init__(self):
        self.target = None          # (station, job, lines, (lo, hi))

    def text(self, t: str):
        t = t.strip()
        if t and self.target:
            station, job, lines, _ = self.target
            lines.append(t)
            station._log(job, t)

    def progress(self, cur: int, total: int):
        if total and self.target:
            _, job, _, (lo, hi) = self.target
            job.progress = lo + (hi - lo) * cur / total


class StationError(Exception):
    pass


class Station:
    def __init__(self, hub, cfg: dict):
        self.hub = hub
        self.cfg = cfg
        self.registry = Registry()
        self.jobs: dict[str, Job] = {}
        self.flash_lock = threading.Lock()       # esptool is not re-entrant
        self.busy_ports: set[str] = set()
        if hasattr(getattr(hub, "modem", None), "pause"):
            hub.modem.station = self            # so the radio link skips ports being flashed
        self.port_cache: dict[str, dict] = {}    # port -> {"pid", "info", "error"}

    # ---------------------------------------------------------------- discovery

    def modem_port(self) -> str | None:
        ser = getattr(getattr(self.hub, "modem", None), "ser", None)
        return getattr(ser, "port", None)

    def scan(self, force: bool = False) -> list[dict]:
        """Espressif USB devices plugged into this PC (the hub modem excluded).

        Each port is asked for INFO once and cached; `force` re-asks all of
        them. While a flash is running nothing is probed, because the board
        being flashed can reappear on a new port mid-job.
        """
        exclude = {e for e in {self.modem_port()} | self.busy_ports if e}
        ports = espressif_ports(exclude)
        present = {p.device for p in ports}
        for gone in set(self.port_cache) - present:
            self.port_cache.pop(gone, None)
        flashing = any(j.state == "running" for j in self.jobs.values())

        def probe(p: PortInfo) -> tuple[str, dict]:
            entry = {"pid": p.pid, "info": None, "error": None}
            try:
                entry["info"] = identify(p.device, wait=1.5)
            except serial.SerialException as e:
                msg = str(e).lower()
                entry["error"] = ("Port busy - close any serial monitor using it"
                                  if "denied" in msg or "busy" in msg else str(e))
            return p.device, entry

        if not flashing:
            todo = [p for p in ports if force or p.device not in self.port_cache
                    or self.port_cache[p.device]["pid"] != p.pid]
            if todo:   # ask every port at once, so a rescan takes ~1.5 s however many are plugged in
                with ThreadPoolExecutor(max_workers=min(16, len(todo))) as ex:
                    for dev, entry in ex.map(probe, todo):
                        self.port_cache[dev] = entry

        out = []
        for p in ports:
            cached = self.port_cache.get(p.device)
            info = (cached or {}).get("info")
            out.append({
                "port": p.device, "description": p.description, "pid": p.pid,
                "download_mode_ready": p.download_capable,
                "info": info, "error": (cached or {}).get("error"),
                "registered": self.registry.get(info.get("mac")) if info else None,
                "probing_paused": flashing and cached is None,
            })
        # The hub's own radio isn't probed (the hub has its port open); show it from what it told the hub.
        link = getattr(self.hub, "modem", None)
        mp = self.modem_port()
        if mp and getattr(link, "connected", False) and mp not in self.busy_ports:
            info = dict(getattr(link, "info", None) or {})
            info.setdefault("role", "modem")
            info.setdefault("board", link.board)
            if link.freq is not None:
                info["freq"] = link.freq
            pid = next((p.pid for p in espressif_ports() if p.device == mp), 0)
            out.insert(0, {"port": mp, "description": "", "pid": pid, "download_mode_ready": pid == USB_JTAG_PID,
                           "info": info if info.get("fw") is not None else None, "error": None,
                           "registered": self.registry.get(info.get("mac")) if info.get("mac") else None,
                           "probing_paused": False, "hub_radio": True})
        for job in self.jobs.values():
            if job.state == "running":
                out.append({"port": job.port, "busy": True, "job": job.id, "info": None, "error": None})
        return out

    def suggest_id(self, role: str, mac: str | None = None) -> int:
        reg = self.registry.get(mac)
        if reg and reg.get("role") == role and reg.get("id"):
            return reg["id"]
        return self.registry.next_free_id(role, except_mac=mac)

    # ---------------------------------------------------------------- jobs

    def start_job(self, port: str, action: str, env: str | None, role: str,
                  want_id: int | None, freq: float | None = None) -> Job:
        if port in self.busy_ports:
            raise StationError(f"{port} is already being set up")
        hub_radio = port == self.modem_port()
        if hub_radio and role != "modem":
            raise StationError("That's the hub's own radio - it can only be set up as the hub modem")
        if role not in ROLE_LABEL:
            raise StationError("Unknown role")
        if action == "flash":
            if not env or not firmware_for(env):
                raise StationError("No firmware for that board in the store - build it in PlatformIO first")
            if firmware_for(env)["role"] != role:
                raise StationError("That firmware is for a different role")
        if role in ("pager", "repeater"):
            lim = 0x0EFF if role == "pager" else 255
            if not want_id or not 1 <= want_id <= lim:
                raise StationError(f"{ROLE_LABEL[role]} number must be 1-{lim}")
        freq = float(freq if freq is not None else self.cfg.get("frequency_mhz", 917.5))
        job = Job(uuid.uuid4().hex[:8], port, action, env, role, want_id, freq)
        self.jobs[job.id] = job
        self.busy_ports.add(port)
        if hub_radio:
            # Reflashing the hub's own radio: let go of its port for the job.
            # Paging is refused with a clear message until it's back.
            self.hub.modem.pause()
            job.paused_link = True
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def _log(self, job: Job, msg: str):
        job.log.append(f"{time.strftime('%H:%M:%S')}  {msg}")
        if len(job.log) > 400:
            del job.log[:100]

    def _run(self, job: Job):
        try:
            mac = None
            if job.action == "flash":
                mac = self._flash(job)
            port = self._wait_for_app(job, mac) if job.action == "flash" else job.port
            info = self._provision(job, port)
            job.result = info
            job.state = "done"
            job.progress = 100
            label = ROLE_LABEL[job.role] + (f" {info.get('id')}" if job.role != "modem" else "")
            job.step = f"Ready: {label}, firmware v{info.get('fw')}, {info.get('freq'):.3f} MHz"
            self._log(job, job.step)
            self.hub._log(f"station: {job.step} ({info.get('mac')})")
            if hasattr(self.hub, "ev"):
                self.hub.ev("device_setup", pager=info.get("id") if job.role == "pager" else None,
                            role=job.role, node_id=info.get("id"), fw=info.get("fw"), mac=info.get("mac"),
                            flashed=job.action == "flash", actor="hub station")
        except Exception as e:                       # noqa: BLE001 - surface every failure to the UI
            job.state = "failed"
            job.error = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            self._log(job, f"FAILED: {e}")
        finally:
            self.busy_ports.discard(job.port)
            if job.paused_link:
                self.hub.modem.resume()
            self.port_cache.clear()              # ports may have moved; re-identify

    # ---------------------------------------------------------------- flashing

    def _enter_download_port(self, job: Job) -> str:
        """Return a port esptool can talk to. The E290 runs TinyUSB CDC, so it
        needs a 1200-baud 'touch' to reboot into the ROM bootloader, which
        shows up as a different (USB-Serial/JTAG) COM port."""
        ports = {p.device: p for p in espressif_ports()}
        p = ports.get(job.port)
        if p is None:
            raise StationError(f"{job.port} is no longer connected")
        if p.download_capable:
            return job.port

        self._log(job, "Rebooting the board into download mode (1200-baud touch)")
        before = set(ports)
        try:
            s = serial.Serial(job.port, 1200)
            try:
                s.dtr = False
            except OSError:
                pass
            time.sleep(0.05)
            s.close()
        except (serial.SerialException, OSError):
            pass                         # the board often drops off the bus mid-touch; that's expected
        end = time.time() + 10
        while time.time() < end:
            time.sleep(0.4)
            now = {q.device: q for q in espressif_ports()}
            fresh = [q for d, q in now.items() if q.download_capable and (d not in before or d == job.port)]
            if fresh:
                self._log(job, f"Download mode on {fresh[0].device}")
                return fresh[0].device
        raise StationError("Board didn't enter download mode. Hold BOOT, tap RST, release BOOT, then try again.")

    def _esptool(self, job: Job, args: list[str], progress_span=(0.0, 100.0)) -> list[str]:
        """Run esptool in-process, capturing its output and progress for `job`.
        Callers hold flash_lock, so only one job uses the logger at a time."""
        import esptool

        lines: list[str] = []
        sink = _EsptoolSink.install()
        sink.target = (self, job, lines, progress_span)
        try:
            esptool.main(args)
        except SystemExit as e:
            if e.code not in (0, None):
                raise StationError(f"esptool exited with {e.code}")
        finally:
            sink.target = None
        return lines

    def _flash(self, job: Job) -> str | None:
        fw = firmware_for(job.env)
        with self.flash_lock:
            job.step = "Entering download mode"
            port = self._enter_download_port(job)
            base = ["--chip", fw.get("chip", "esp32s3"), "--port", port, "--baud", "921600",
                    "--connect-attempts", "4"]

            job.step = "Checking the board"
            lines = self._esptool(job, base + ["--after", "no-reset", "flash-id"], (0, 5))
            text = "\n".join(lines)
            mac = next(iter(re.findall(r"^MAC:\s+([0-9a-f:]{17})", text, re.M)), None)
            psram = re.search(r"Embedded PSRAM (\d+)MB", text)
            want = expected_psram_mb(fw)
            if want and psram and int(psram.group(1)) != want:
                raise StationError(
                    f"This board has {psram.group(1)} MB PSRAM but {fw['env']} is for a board with "
                    f"{want} MB. Pick the {'V4-R8' if psram.group(1) == '8' else 'V4'} firmware.")

            job.step = f"Writing {fw['env']} v{fw['fw_version']}"
            parts = []
            for part in fw["parts"]:
                parts += [part["offset"], str(pathlib.Path(fw["dir"]) / part["file"])]
            self._esptool(job, base + ["--before", "no-reset", "--after", "hard-reset",
                                       "write-flash", "-z", "--flash-mode", "keep",
                                       "--flash-freq", "keep", "--flash-size", "keep", *parts],
                          (5, 90))
            if "Hash of data verified" not in "\n".join(job.log[-60:]):
                self._log(job, "Warning: esptool didn't report hash verification")
            return mac

    def _wait_for_app(self, job: Job, mac: str | None, timeout: float = 25) -> str:
        """After reset the board re-enumerates, maybe on another COM port.
        Find it by asking each Espressif port for INFO (matching MAC if known)."""
        job.step = "Waiting for the board to restart"
        exclude = {self.modem_port()} | (self.busy_ports - {job.port})
        end = time.time() + timeout
        time.sleep(2.0)
        while time.time() < end:
            for p in espressif_ports({e for e in exclude if e}):
                try:
                    info = identify(p.device, wait=1.2)
                except serial.SerialException:
                    continue
                if info and (mac is None or info.get("mac") == mac):
                    if p.device != job.port:
                        self._log(job, f"Board is back on {p.device}")
                    return p.device
            time.sleep(0.8)
        raise StationError("Flashed, but the board didn't come back. Unplug it, plug it back in and use 'Set up only'.")

    # ---------------------------------------------------------------- provisioning

    def _provision(self, job: Job, port: str) -> dict:
        job.step = "Setting number and frequency"
        job.progress = max(job.progress, 92)
        info = identify(port)
        if not info:
            raise StationError("Board isn't answering - is it running PageForce firmware?")
        if info.get("role") != job.role:
            raise StationError(f"Board is running {info.get('role')} firmware, not {job.role}")
        mac = info.get("mac")

        if job.role in ("pager", "repeater"):
            other = self.registry.owner_of(job.role, job.want_id, except_mac=mac)
            if other:
                self._log(job, f"Note: {job.role} {job.want_id} was registered to {other}; reassigning")
            cmds = []
            if info.get("id") != job.want_id:
                cmds.append(f"id {job.want_id}")
            if abs(float(info.get("freq", 0)) - job.freq) > 0.0005:
                cmds.append(f"freq {job.freq:.3f}")
            if cmds:
                self._log(job, "Sending: " + "; ".join(cmds))
                command(port, cmds, wait=1.0)
        else:
            if abs(float(info.get("freq", 0)) - job.freq) > 0.0005:
                self._log(job, f"Sending: FREQ {job.freq:.3f}")
                command(port, [f"FREQ {job.freq:.3f}"], wait=1.0)

        info = identify(port, wait=6)      # a pager redraws its e-paper (~2 s) after `id`
        if not info:
            raise StationError("Board stopped answering after setup")
        if job.role != "modem" and info.get("id") != job.want_id:
            raise StationError(f"Number didn't stick (board reports {info.get('id')})")
        if abs(float(info.get("freq", 0)) - job.freq) > 0.0005:
            raise StationError(f"Frequency didn't stick (board reports {info.get('freq')})")

        if job.role in ("pager", "repeater"):
            self.registry.release(job.role, job.want_id, except_mac=mac)
        self.registry.update(mac, role=job.role, id=info.get("id"), fw=info.get("fw"),
                             board=info.get("board"), freq=info.get("freq"), env=job.env)
        return info
