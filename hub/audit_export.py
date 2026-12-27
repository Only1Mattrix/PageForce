"""Export the sealed audit log for lawyers, insurers or investigators.

The package is a zip holding:
  * a branded PDF of the entries in the chosen dates, with the verification result
  * audit.jsonl, the complete log (the chain can only be checked from its start)
  * verify_audit.py, a short stand-alone script anyone can run to check it
  * SHA256SUMS.txt and README.txt
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import zipfile

import events as ev_mod
import paths
import reports


def package(audit: ev_mod.AuditLog, start: str, end: str, church: str = "") -> tuple[bytes, str, str]:
    t0, t1 = reports.day_range(start, end)
    v = audit.verify()
    rows = audit.entries(t0, t1)
    for r in rows:
        r["label"] = ev_mod.TYPES.get(r.get("type"), r.get("type"))
    multi = (t1 - t0) > 86400 + 1
    period = reports.fmt_day(t0) if not multi else f"{reports.fmt_day(t0)} to {reports.fmt_day(t1)}"
    status = "PASSED - chain intact" if v["ok"] else f"FAILED - {v['problem']}"
    rep = {
        "report": "audit", "title": "Sealed audit log", "church": church, "period": period, "subject": "",
        "start": t0, "end": t1, "signatures": True, "count": len(rows), "notes": [],
        "about": "Extract from PageForce's append-only audit log. Each entry carries a SHA-256 fingerprint "
                 "of the entry before it, so changing, removing or reordering any entry after it was "
                 "written breaks the chain from that point. Names are kept in this log.",
        "summary": [("Verification", "Passed" if v["ok"] else "FAILED"), ("Entries in period", len(rows)),
                    ("Entries in whole log", v["count"])],
        "sections": [
            {"title": "Verification", "columns": ["Check", "Result"], "widths": [0.3, 0.7], "note": "",
             "empty": "", "rows": [
                ["Checked", reports.fmt_time(dt.datetime.now().timestamp(), True)],
                ["Result", status],
                ["Entries checked", str(v["count"])],
                ["Log starts", reports.fmt_time(v["first"], True) if v["first"] else "-"],
                ["Last entry", reports.fmt_time(v["last"], True) if v["last"] else "-"],
                ["Seal (last entry's SHA-256)", v["head"]],
             ]},
            {"title": "Entries", "columns": ["#", "Time", "Event", "What happened", "Fingerprint"],
             "widths": [0.06, 0.15, 0.15, 0.49, 0.15], "note": "", "empty": "No entries in this period.",
             "rows": [[str(r["seq"]), reports.fmt_time(r["ts"], multi), r["label"], reports.describe(r),
                       r["hash"][:12]] for r in rows]},
            {"title": "How to check this log yourself", "columns": [], "rows": [], "empty": "",
             "note": "The zip file this report came in holds the complete log (audit.jsonl) and a short "
                     "script (verify_audit.py). With Python 3 installed, run:  python verify_audit.py "
                     "audit.jsonl  - it re-computes every fingerprint and prints the seal, which should "
                     "match the seal above. SHA256SUMS.txt lists the fingerprint of each file in the zip."},
        ],
    }
    rep["sections"][2]["columns"] = []
    pdf_bytes, fp_ = reports.pdf(rep, seal=v["head"], generated_by="PageForce Hub (sealed audit log)")
    log_bytes = audit.path.read_bytes() if audit.path.exists() else b""
    verifier = (paths.HERE / "verify_audit.py").read_bytes()
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H%M")
    base = f"PageForce audit log {stamp}"
    readme = (
        f"PageForce sealed audit log\n"
        f"{('Church: ' + church) if church else ''}\n"
        f"Exported: {dt.datetime.now().isoformat(timespec='seconds')}\n"
        f"Period in the PDF: {period}\n"
        f"Verification at export: {status}\n"
        f"Entries in the log: {v['count']}\n"
        f"Seal (SHA-256 of the last entry): {v['head']}\n\n"
        "Files\n"
        "  audit-log.pdf     readable extract for the period above\n"
        "  audit.jsonl       the complete log, one JSON entry per line\n"
        "  verify_audit.py   checks the chain: python verify_audit.py audit.jsonl\n"
        "  SHA256SUMS.txt    SHA-256 of each file\n\n"
        "The log is tamper-evident: an entry changed, removed or reordered after it was written\n"
        "breaks the chain. It is not tamper-proof: someone with access to the hub computer could\n"
        "delete the whole log, which is why the seal is printed on every export.\n"
    )
    files = {"audit-log.pdf": pdf_bytes, "audit.jsonl": log_bytes, "verify_audit.py": verifier,
             "README.txt": readme.encode()}
    sums = "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in files.items())
    files["SHA256SUMS.txt"] = sums.encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in files.items():
            z.writestr(f"{base}/{n}", b)
    return buf.getvalue(), base + ".zip", v["head"]
