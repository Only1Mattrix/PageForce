"""What happened, for reports and for the audit log.

Two records of the same events:

* **EventStore** (pageforce.db, SQLite): what the Reports tab searches and
  prints. Children's and families' names are removed from it after
  `name_retention_days` (90 by default); the counts and times stay.

* **AuditLog** (audit/audit.jsonl): append-only. Each line carries the
  SHA-256 of the line before it, so editing, removing or reordering any
  entry breaks the chain at that point, and `verify()` says where. It is
  tamper-evident, not tamper-proof: someone with access to the laptop could
  delete the whole file. Printing or emailing the chain's latest seal now and
  then fixes everything up to that point. Names stay in the audit log (any
  change would break the seal); an admin can delete whole years.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import threading
import time

import paths

DB_PATH = paths.DATA / "pageforce.db"
AUDIT_DIR = paths.DATA / "audit"

GENESIS = "0" * 64

# Event types, grouped the way the Reports tab filters them
TYPES = {
    "page_sent": "Page sent",
    "page_delivered": "Page delivered",
    "page_acknowledged": "Page answered",
    "page_no_response": "No response",
    "page_not_delivered": "Not delivered",
    "page_cancelled": "Page cancelled",
    "security_call": "Security called",
    "security_responded": "Security responded",
    "find_started": "Search started",
    "find_searching": "Security searching",
    "find_ended": "Search ended",
    "pager_assigned": "Pager handed out",
    "pager_returned": "Pager returned",
    "radio_connected": "Radio connected",
    "radio_lost": "Radio disconnected",
    "battery_low": "Battery low",
    "device_setup": "Device set up",
    "teacher_signin": "Teacher signed in",
    "pin_locked": "Too many wrong PINs",
    "settings_changed": "Settings changed",
    "report_exported": "Report exported",
    "audit_exported": "Audit log exported",
    "hub_started": "Hub started",
}
GROUPS = {
    "pages": ["page_sent", "page_delivered", "page_acknowledged", "page_no_response",
              "page_not_delivered", "page_cancelled"],
    "security": ["security_call", "security_responded", "find_started", "find_searching", "find_ended"],
    "pagers": ["pager_assigned", "pager_returned"],
    "system": ["radio_connected", "radio_lost", "battery_low", "device_setup", "hub_started"],
    "access": ["teacher_signin", "pin_locked", "settings_changed", "report_exported", "audit_exported"],
}
FIELDS = ("pager", "room", "child", "family", "staff", "kind", "text", "actor", "ref")
NAME_FIELDS = ("child", "family", "text")      # what retention removes


def canonical(rec: dict) -> bytes:
    return json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class AuditLog:
    """Hash-chained, append-only JSON Lines."""

    def __init__(self, directory: pathlib.Path | None = None):
        self.dir = directory or AUDIT_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "audit.jsonl"
        self.lock = threading.Lock()
        self.seq, self.head = 0, GENESIS
        if self.path.exists():
            last = None
            with open(self.path, "rb") as f:
                for line in f:
                    if line.strip():
                        last = line
            if last:
                try:
                    rec = json.loads(last)
                    self.seq, self.head = int(rec["seq"]), rec["hash"]
                except (ValueError, KeyError):
                    # damaged last line: keep appending; verify() will report it
                    self.seq = sum(1 for _ in open(self.path, "rb"))

    def append(self, rec: dict) -> dict:
        with self.lock:
            body = dict(rec, seq=self.seq + 1, prev=self.head)
            body["hash"] = hashlib.sha256(canonical(body)).hexdigest()
            with open(self.path, "ab") as f:
                f.write(canonical(body) + b"\n")
                f.flush()
                try:
                    import os
                    os.fsync(f.fileno())
                except OSError:
                    pass
            self.seq, self.head = body["seq"], body["hash"]
            return body

    def entries(self, since: float = 0, until: float = float("inf")) -> list[dict]:
        out = []
        if not self.path.exists():
            return out
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if since <= rec.get("ts", 0) <= until:
                    out.append(rec)
        return out

    def verify(self) -> dict:
        """Walk the whole chain. ok=False names the first entry that doesn't match."""
        result = {"ok": True, "count": 0, "first": None, "last": None, "head": GENESIS, "problem": None}
        if not self.path.exists():
            return result
        prev, n = GENESIS, 0
        with open(self.path, "rb") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    return dict(result, ok=False, count=n, head=prev,
                                problem=f"line {lineno} is not a valid entry")
                claimed = rec.pop("hash", None)
                if rec.get("prev") != prev:
                    return dict(result, ok=False, count=n, head=prev,
                                problem=f"entry {rec.get('seq', lineno)} doesn't follow the one before it "
                                        "(an entry was removed, added or reordered)")
                if rec.get("seq") != n + 1:
                    return dict(result, ok=False, count=n, head=prev,
                                problem=f"entry numbering jumps at line {lineno}")
                if hashlib.sha256(canonical(rec)).hexdigest() != claimed:
                    return dict(result, ok=False, count=n, head=prev,
                                problem=f"entry {rec['seq']} was changed after it was written")
                n += 1
                prev = claimed
                result["first"] = result["first"] or rec.get("ts")
                result["last"] = rec.get("ts")
        return dict(result, count=n, head=prev)


class EventStore:
    def __init__(self, db_path: pathlib.Path | None = None, audit: AuditLog | None = None,
                 retention_days: int = 90):
        self.path = db_path or DB_PATH
        self.audit = audit if audit is not None else AuditLog()
        self.retention_days = retention_days
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, ts REAL NOT NULL, type TEXT NOT NULL,
            pager INTEGER, room TEXT, child TEXT, family TEXT, staff TEXT, kind TEXT,
            text TEXT, actor TEXT, ref TEXT, detail TEXT, redacted INTEGER DEFAULT 0)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS ev_ts ON events(ts)")
        self.db.execute("CREATE INDEX IF NOT EXISTS ev_type ON events(type)")
        self.db.commit()
        self._last_purge = 0.0
        self.purge()

    def record(self, type_: str, **f) -> None:
        """Store one event in both records. Never raises: reporting must not stop paging."""
        ts = f.pop("ts", None) or time.time()
        row = {k: f.pop(k, None) for k in FIELDS}
        detail = {k: v for k, v in f.items() if v is not None}
        try:
            with self.lock:
                self.db.execute(
                    "INSERT INTO events (ts,type,pager,room,child,family,staff,kind,text,actor,ref,detail) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, type_, row["pager"], row["room"], row["child"], row["family"], row["staff"],
                     row["kind"], row["text"], row["actor"], row["ref"],
                     json.dumps(detail) if detail else None))
                self.db.commit()
        except sqlite3.Error as e:
            print(f"events: could not store {type_}: {e}")
        try:
            self.audit.append({"ts": round(ts, 3), "type": type_,
                               **{k: v for k, v in row.items() if v is not None},
                               **({"detail": detail} if detail else {})})
        except OSError as e:
            print(f"audit: could not append {type_}: {e}")
        if time.time() - self._last_purge > 3600:
            self.purge()

    def purge(self) -> int:
        """Remove children's and families' names from events older than the retention period."""
        self._last_purge = time.time()
        if not self.retention_days or self.retention_days <= 0:
            return 0
        cutoff = time.time() - self.retention_days * 86400
        with self.lock:
            cur = self.db.execute(
                "UPDATE events SET child=NULL, family=NULL, text=NULL, redacted=1 "
                "WHERE ts < ? AND redacted=0 AND (child IS NOT NULL OR family IS NOT NULL OR text IS NOT NULL)",
                (cutoff,))
            self.db.commit()
            return cur.rowcount

    def query(self, since: float = 0, until: float | None = None, types: list[str] | None = None,
              q: str = "", pager: int | None = None, room: str = "", limit: int = 5000) -> list[dict]:
        sql = "SELECT id,ts,type,pager,room,child,family,staff,kind,text,actor,ref,detail,redacted FROM events WHERE ts >= ?"
        args: list = [since]
        if until is not None:
            sql += " AND ts <= ?"
            args.append(until)
        if types:
            sql += f" AND type IN ({','.join('?' * len(types))})"
            args += list(types)
        if pager is not None:
            sql += " AND pager = ?"
            args.append(pager)
        if room:
            sql += " AND room = ?"
            args.append(room)
        if q:
            like = f"%{q.strip()}%"
            sql += " AND (child LIKE ? OR family LIKE ? OR text LIKE ? OR staff LIKE ?)"
            args += [like] * 4
        sql += " ORDER BY ts, id LIMIT ?"
        args.append(limit)
        with self.lock:
            rows = self.db.execute(sql, args).fetchall()
        keys = ("id", "ts", "type", "pager", "room", "child", "family", "staff", "kind", "text",
                "actor", "ref", "detail", "redacted")
        out = []
        for r in rows:
            d = dict(zip(keys, r))
            d["detail"] = json.loads(d["detail"]) if d["detail"] else {}
            d["label"] = TYPES.get(d["type"], d["type"])
            out.append(d)
        return out
