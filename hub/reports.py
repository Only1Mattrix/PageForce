"""Reports: turn recorded events into readable tables, and print them as branded PDFs.

`build()` returns a plain dict (title, summary, sections of rows) that the
Reports tab shows as a preview and `pdf()` prints. Both use the same data, so
the preview is what gets exported.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import statistics
import time

import paths

ASSETS = paths.HERE / "report_assets"

KIND_LABELS = {"page": "Page parent", "emergency": "Emergency", "clothes": "Needs clothes",
               "general": "General message", "security": "Call security",
               "security_emergency": "Security emergency"}
URGENT = ("emergency", "security_emergency")
REMOVED = "(removed after retention period)"

PRESETS = {
    "service_summary": {
        "title": "Service summary",
        "about": "Everything that happened in the period: pages, how fast parents answered, "
                 "security calls and pagers handed out.",
    },
    "incident": {
        "title": "Incident report",
        "about": "Minute-by-minute record for one child, family or pager, with space for "
                 "signatures. Use for insurance or for anyone you need to show what staff did.",
        "needs_subject": True,
    },
    "emergencies": {
        "title": "Emergencies and security",
        "about": "Emergency pages, calls to security and pager searches, with who responded and how fast.",
    },
    "unanswered": {
        "title": "Unanswered pages",
        "about": "Pages a parent didn't answer or that didn't reach the pager, and how each one ended.",
    },
    "custody": {
        "title": "Pager hand-out log",
        "about": "Which family had which pager, when it went out and when it came back.",
    },
    "system": {
        "title": "System health",
        "about": "Hub start-ups, radio connections, low batteries and devices set up.",
    },
    "access": {
        "title": "Access and changes",
        "about": "Teacher sign-ins, wrong-PIN lockouts, settings changes and report exports.",
    },
    "custom": {
        "title": "Event log",
        "about": "Every recorded event that matches the filters, in order.",
        "uses_types": True,
    },
}


# ------------------------------------------------------------------ helpers
def day_range(start: str, end: str) -> tuple[float, float]:
    """'YYYY-MM-DD' strings (local time) to timestamps covering whole days."""
    today = dt.date.today()
    s = dt.date.fromisoformat(start) if start else today
    e = dt.date.fromisoformat(end) if end else s
    if e < s:
        s, e = e, s
    t0 = dt.datetime.combine(s, dt.time.min).timestamp()
    t1 = dt.datetime.combine(e, dt.time.max).timestamp()
    return t0, t1


def fmt_time(ts: float | None, with_date: bool = False) -> str:
    if not ts:
        return ""
    d = dt.datetime.fromtimestamp(ts)
    t = d.strftime("%I:%M:%S %p").lstrip("0")
    return f"{d.strftime('%a %b')} {d.day}, {t}" if with_date else t


def fmt_day(ts: float) -> str:
    d = dt.datetime.fromtimestamp(ts)
    return f"{d.strftime('%A, %B')} {d.day}, {d.year}"


def fmt_secs(s: float | None) -> str:
    if s is None:
        return ""
    s = int(round(s))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min {s:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


def name_of(e: dict, field: str = "child") -> str:
    v = e.get(field)
    if v:
        return v
    return REMOVED if e.get("redacted") else ""


def pager_label(n) -> str:
    return f"#{n}" if n is not None else ""


def describe(e: dict) -> str:
    """One readable line for an event, for timelines."""
    d, t = e.get("detail") or {}, e["type"]
    kind = KIND_LABELS.get(e.get("kind") or "", e.get("kind") or "")
    who = name_of(e)
    if t == "page_sent":
        bits = [kind]
        if who:
            bits.append(f"for {who}")
        if e.get("pager") is not None:
            bits.append(f"to pager {pager_label(e['pager'])}")
        if e.get("room"):
            bits.append(f"from {e['room']}")
        msg = " ".join(bits)
        return msg + (f': "{e["text"]}"' if e.get("text") else "")
    if t == "page_delivered":
        return f"Pager {pager_label(e.get('pager'))} received it after {fmt_secs(d.get('seconds'))}" + \
               (f" ({d['path']})" if d.get("path") and d["path"] != "direct" else "")
    if t == "page_acknowledged":
        return f"Parent pressed the button on pager {pager_label(e.get('pager'))}, " \
               f"{fmt_secs(d.get('seconds'))} after the page"
    if t == "page_no_response":
        return f"No answer on pager {pager_label(e.get('pager'))} after {fmt_secs(d.get('seconds'))} " \
               "- teacher told to send a runner"
    if t == "page_not_delivered":
        return f"Pager {pager_label(e.get('pager'))} didn't receive it after {d.get('tries', '?')} tries " \
               "(out of range, switched off or flat battery)"
    if t == "page_cancelled":
        return f"{kind or 'Page'} cancelled" + (f" on pager {pager_label(e['pager'])}" if e.get("pager") else "")
    if t == "security_call":
        return f"{kind} from {e.get('room') or 'the hub'}" + (f" to {e['staff']}" if e.get("staff") else "") + \
               (f': "{e["text"]}"' if e.get("text") else "")
    if t == "security_responded":
        return f"{e.get('staff') or 'Security'} responded after {fmt_secs(d.get('seconds'))}"
    if t == "find_started":
        fam = name_of(e, "family")
        return f"Search started for pager {pager_label(e.get('pager'))}" + (f" ({fam})" if fam else "") + \
               (f", asked by {e['room']}" if e.get("room") else "")
    if t == "find_searching":
        return f"{e.get('staff') or 'Security'} is searching for pager {pager_label(e.get('pager'))}"
    if t == "find_ended":
        return f"Search for pager {pager_label(e.get('pager'))} ended: {d.get('how', 'stopped')}" + \
               (f" after {fmt_secs(d.get('seconds'))}" if d.get("seconds") is not None else "")
    if t == "pager_assigned":
        fam, kids = name_of(e, "family"), name_of(e)
        if d.get("role") == "security":
            return f"Pager {pager_label(e.get('pager'))} given to security staff {e.get('staff') or ''}".strip()
        return f"Pager {pager_label(e.get('pager'))} handed to {fam or 'a family'}" + (f" for {kids}" if kids else "")
    if t == "pager_returned":
        fam = name_of(e, "family") or e.get("staff") or ""
        return f"Pager {pager_label(e.get('pager'))} returned" + (f" by {fam}" if fam else "") + \
               (f" after {d['minutes']} min" if d.get("minutes") is not None else "")
    if t == "radio_connected":
        return f"Hub radio connected on {d.get('port', '?')}"
    if t == "radio_lost":
        return f"Hub radio disconnected from {d.get('port', '?')}"
    if t == "battery_low":
        return f"Low battery on {d.get('node') or pager_label(e.get('pager'))} ({d.get('mv')} mV)"
    if t == "device_setup":
        return f"{(d.get('role') or 'device').title()} {d.get('node_id', '')} " + \
               ("flashed" if d.get("flashed") else "set up") + (f" with firmware {d['fw']}" if d.get("fw") else "")
    if t == "teacher_signin":
        return f"Teacher sign-in from {e.get('actor') or '?'}"
    if t == "pin_locked":
        return f"Too many wrong PINs from {e.get('actor') or '?'} - sign-in paused"
    if t == "settings_changed":
        return "Settings changed: " + ", ".join(d.get("what") or [])
    if t == "report_exported":
        return f"Report exported: {d.get('report', '')}"
    if t == "audit_exported":
        return "Sealed audit log exported"
    if t == "hub_started":
        return "Hub software started"
    return e.get("label") or t


# ------------------------------------------------------------- lifecycles
def page_lifecycles(events: list[dict]) -> list[dict]:
    """One row per family page (not security), following its later events by msg id."""
    out, by_ref = [], {}
    for e in events:
        if e["type"] == "page_sent" and (e.get("kind") or "") not in ("security", "security_emergency"):
            row = {"ts": e["ts"], "room": e.get("room") or "", "child": name_of(e), "pager": e.get("pager"),
                   "kind": e.get("kind") or "page", "text": e.get("text") or "", "sender": e.get("actor") or "",
                   "delivered": None, "answered": None, "outcome": "Still open", "ended": None,
                   "family": name_of(e, "family")}
            out.append(row)
            by_ref[(e.get("ref"), e.get("pager"))] = row
            continue
        row = by_ref.get((e.get("ref"), e.get("pager")))
        if not row:
            continue
        sec = (e.get("detail") or {}).get("seconds")
        if e["type"] == "page_delivered":
            row["delivered"] = sec
        elif e["type"] == "page_acknowledged":
            row["answered"], row["outcome"], row["ended"] = sec, "Answered", e["ts"]
        elif e["type"] == "page_no_response" and row["outcome"] == "Still open":
            row["outcome"] = "No response"
        elif e["type"] == "page_not_delivered" and row["outcome"] in ("Still open",):
            row["outcome"] = "Not delivered"
        elif e["type"] == "page_cancelled" and row["outcome"] != "Answered":
            row["outcome"] = row["outcome"] + ", then cancelled" if row["outcome"] != "Still open" else "Cancelled"
            row["ended"] = e["ts"]
    return out


def security_calls(events: list[dict]) -> list[dict]:
    """Calls to security from a room. Searches page security too; those are in searches()."""
    out, by_ref = [], {}
    finds = {e.get("ref") for e in events if e["type"] == "find_started"}
    for e in events:
        if e["type"] == "security_call" and e.get("ref") not in finds:
            row = {"ts": e["ts"], "room": e.get("room") or "Hub", "kind": e.get("kind") or "security",
                   "text": e.get("text") or "", "sent_to": e.get("staff") or "", "responders": [],
                   "first": None, "outcome": "No response recorded"}
            out.append(row)
            by_ref[e.get("ref")] = row
        elif e["type"] == "security_responded" and e.get("ref") in by_ref:
            row = by_ref[e["ref"]]
            sec = (e.get("detail") or {}).get("seconds")
            row["responders"].append(f"{e.get('staff') or 'Security'} ({fmt_secs(sec)})")
            if row["first"] is None:
                row["first"], row["outcome"] = sec, "Responded"
        elif e["type"] == "page_cancelled" and e.get("ref") in by_ref and by_ref[e["ref"]]["first"] is None:
            by_ref[e["ref"]]["outcome"] = "Cancelled"
    return out


def searches(events: list[dict]) -> list[dict]:
    out, by_ref = [], {}
    for e in events:
        if e["type"] == "find_started":
            row = {"ts": e["ts"], "pager": e.get("pager"), "family": name_of(e, "family"),
                   "room": e.get("room") or "", "guard": "", "how": "Still searching", "secs": None}
            out.append(row)
            by_ref[e.get("ref")] = row
        elif e.get("ref") in by_ref:
            row = by_ref[e["ref"]]
            if e["type"] == "find_searching":
                row["guard"] = e.get("staff") or ""
            elif e["type"] == "find_ended":
                d = e.get("detail") or {}
                row["how"], row["secs"] = d.get("how", "ended"), d.get("seconds")
    return out


def custody(events: list[dict]) -> list[dict]:
    out, open_ = [], {}
    for e in events:
        if e["type"] == "pager_assigned":
            d = e.get("detail") or {}
            if e.get("pager") in open_:
                open_[e["pager"]]["back"] = "Reassigned"
            row = {"pager": e.get("pager"), "out": e["ts"], "back": None, "minutes": None,
                   "family": e.get("staff") + " (security)" if d.get("role") == "security" else name_of(e, "family"),
                   "children": name_of(e), "rooms": e.get("room") or "", "by": e.get("actor") or ""}
            out.append(row)
            open_[e.get("pager")] = row
        elif e["type"] == "pager_returned":
            row = open_.pop(e.get("pager"), None)
            if row is None:       # handed out before the period started
                row = {"pager": e.get("pager"), "out": None, "family": name_of(e, "family") or e.get("staff") or "",
                       "children": name_of(e), "rooms": "", "by": ""}
                out.append(row)
            row["back"] = e["ts"]
            row["minutes"] = (e.get("detail") or {}).get("minutes")
    return out


# ------------------------------------------------------------------- build
def _section(title, columns, rows, note="", widths=None, empty="Nothing recorded."):
    return {"title": title, "columns": columns, "rows": rows, "note": note, "widths": widths, "empty": empty}


def _timeline(events, title="Timeline", multi_day=False):
    rows = [[fmt_time(e["ts"], multi_day), e.get("label") or e["type"], describe(e)] for e in events]
    return _section(title, ["Time", "Event", "What happened"], rows, widths=[0.17, 0.17, 0.66])


def _page_rows(pages, multi_day):
    return [[fmt_time(p["ts"], multi_day), p["room"], p["child"], pager_label(p["pager"]),
             KIND_LABELS.get(p["kind"], p["kind"]), fmt_secs(p["delivered"]), fmt_secs(p["answered"]),
             p["outcome"]] for p in pages]


PAGE_COLS = ["Sent", "Room", "Child", "Pager", "Type", "Received", "Answered in", "Outcome"]
PAGE_W = [0.12, 0.11, 0.17, 0.07, 0.13, 0.1, 0.12, 0.18]


def build(report: str, events: list[dict], *, start: str, end: str, subject: str = "",
          pager: int | None = None, types: list[str] | None = None, church: str = "",
          retention_days: int = 90) -> dict:
    preset = PRESETS.get(report) or PRESETS["custom"]
    t0, t1 = day_range(start, end)
    multi = (t1 - t0) > 86400 + 1
    period = fmt_day(t0) if not multi else f"{fmt_day(t0)} to {fmt_day(t1)}"
    pages = page_lifecycles(events)
    answered = [p["answered"] for p in pages if p["answered"] is not None]
    redacted = any(e.get("redacted") for e in events)
    r = {"report": report, "title": preset["title"], "about": preset["about"], "church": church,
         "period": period, "start": t0, "end": t1, "subject": subject or (pager_label(pager) if pager else ""),
         "summary": [], "sections": [], "signatures": False, "count": len(events),
         "notes": []}
    if redacted:
        r["notes"].append(f"Children's and families' names are removed from this report's records after "
                          f"{retention_days} days. Counts and times are kept.")

    if report == "service_summary":
        calls, finds, cust = security_calls(events), searches(events), custody(events)
        r["summary"] = [
            ("Pages sent", len(pages)),
            ("Answered", len(answered)),
            ("Typical answer time", fmt_secs(statistics.median(answered)) if answered else "-"),
            ("No response / not delivered",
             sum(1 for p in pages if p["outcome"].startswith(("No response", "Not delivered")))),
            ("Emergency pages", sum(1 for p in pages if p["kind"] in URGENT)),
            ("Security calls", len(calls)),
            ("Pager searches", len(finds)),
            ("Pagers handed out", sum(1 for c in cust if c["out"])),
        ]
        rooms = {}
        for p in pages:
            rm = rooms.setdefault(p["room"] or "(none)", {"n": 0, "a": []})
            rm["n"] += 1
            if p["answered"] is not None:
                rm["a"].append(p["answered"])
        r["sections"].append(_section("Pages by room", ["Room", "Pages", "Answered", "Typical answer time"],
                                      [[k, v["n"], len(v["a"]), fmt_secs(statistics.median(v["a"])) if v["a"] else "-"]
                                       for k, v in sorted(rooms.items())], widths=[0.4, 0.15, 0.15, 0.3]))
        r["sections"].append(_section("Every page", PAGE_COLS, _page_rows(pages, multi), widths=PAGE_W))
        if calls:
            r["sections"].append(_security_section(calls, multi))
        if finds:
            r["sections"].append(_search_section(finds, multi))
        follow = [p for p in pages if p["outcome"] not in ("Answered", "Cancelled")]
        still_out = [c for c in cust if c["out"] and not c["back"]]
        rows = [[fmt_time(p["ts"], multi), f"Page to {pager_label(p['pager'])} ({p['child'] or p['room']})",
                 p["outcome"]] for p in follow]
        rows += [[fmt_time(c["out"], multi), f"Pager {pager_label(c['pager'])} still out ({c['family']})",
                  "Not returned"] for c in still_out]
        r["sections"].append(_section("To follow up", ["Time", "Item", "Status"], rows,
                                      widths=[0.17, 0.53, 0.3], empty="Nothing left open."))

    elif report == "incident":
        subj = subject or (pager_label(pager) if pager is not None else "")
        r["summary"] = [("Subject", subj or "Not chosen"), ("Events", len(events))]
        if pages:
            r["summary"].append(("Pages", len(pages)))
            if answered:
                r["summary"].append(("Fastest answer", fmt_secs(min(answered))))
        if events:
            r["summary"].append(("First event", fmt_time(events[0]["ts"], multi)))
            r["summary"].append(("Last event", fmt_time(events[-1]["ts"], multi)))
        r["sections"].append(_timeline(events, "What happened, in order", multi))
        if pages:
            r["sections"].append(_section("Pages", PAGE_COLS, _page_rows(pages, multi), widths=PAGE_W))
        r["sections"].append(_section("Staff notes", [], [], note="Describe what staff saw and did, "
                                      "and anything not recorded by PageForce.", empty="") | {"lines": True})
        r["signatures"] = True

    elif report == "emergencies":
        urgent = [p for p in pages if p["kind"] in URGENT]
        calls, finds = security_calls(events), searches(events)
        r["summary"] = [("Emergency pages", len(urgent)), ("Security calls", len(calls)),
                        ("Pager searches", len(finds))]
        r["sections"].append(_section("Emergency pages", PAGE_COLS, _page_rows(urgent, multi), widths=PAGE_W,
                                      empty="No emergency pages."))
        r["sections"].append(_security_section(calls, multi))
        r["sections"].append(_search_section(finds, multi))

    elif report == "unanswered":
        miss = [p for p in pages if p["outcome"] != "Answered"]
        r["summary"] = [("Pages sent", len(pages)), ("Not answered", len(miss)),
                        ("Not delivered", sum(1 for p in miss if p["outcome"].startswith("Not delivered")))]
        r["sections"].append(_section("Pages not answered on the pager", PAGE_COLS, _page_rows(miss, multi),
                                      widths=PAGE_W, empty="Every page was answered.",
                                      note="\"No response\" means the pager received the page but the button "
                                           "wasn't pressed; the teacher was told to send a runner."))

    elif report == "custody":
        cust = custody(events)
        r["summary"] = [("Handed out", sum(1 for c in cust if c["out"])),
                        ("Returned", sum(1 for c in cust if c["back"])),
                        ("Still out", sum(1 for c in cust if c["out"] and not c["back"]))]
        rows = [[pager_label(c["pager"]), c["family"], c["children"], c["rooms"],
                 fmt_time(c["out"], multi) if c["out"] else "before period",
                 (fmt_time(c["back"], multi) if isinstance(c["back"], float) else c["back"]) or "Still out",
                 f"{c['minutes']} min" if c.get("minutes") is not None else ""] for c in cust]
        r["sections"].append(_section("Pagers", ["Pager", "Given to", "Children", "Rooms", "Out", "Back", "Kept"],
                                      rows, widths=[0.07, 0.19, 0.22, 0.12, 0.15, 0.15, 0.1]))

    elif report in ("system", "access", "custom"):
        sel = types if (report == "custom" and types) else None
        evs = [e for e in events if not sel or e["type"] in sel]
        counts = {}
        for e in evs:
            counts[e.get("label") or e["type"]] = counts.get(e.get("label") or e["type"], 0) + 1
        r["summary"] = sorted(counts.items(), key=lambda kv: -kv[1])[:8] or [("Events", 0)]
        r["sections"].append(_timeline(evs, "Events", multi))
        if report == "system":
            r["notes"].append("A gap between \"Hub radio disconnected\" and \"connected\" is time pages could not be sent.")
    return r


def _security_section(calls, multi):
    rows = [[fmt_time(c["ts"], multi), c["room"], KIND_LABELS.get(c["kind"], c["kind"]), c["sent_to"],
             ", ".join(c["responders"]) or "-", c["outcome"]] for c in calls]
    return _section("Calls to security", ["Time", "From", "Type", "Sent to", "Responded (time)", "Outcome"], rows,
                    widths=[0.13, 0.12, 0.16, 0.2, 0.24, 0.15], empty="No calls to security.")


def _search_section(finds, multi):
    rows = [[fmt_time(f["ts"], multi), pager_label(f["pager"]), f["family"], f["room"] or "Pager desk",
             f["guard"] or "-", (f["how"] or "")[:1].upper() + (f["how"] or "")[1:], fmt_secs(f["secs"])] for f in finds]
    return _section("Pager searches", ["Started", "Pager", "Family", "Asked by", "Searcher", "Result", "Took"], rows,
                    widths=[0.13, 0.08, 0.2, 0.13, 0.13, 0.21, 0.12], empty="No pager searches.")


def filename(report: dict) -> str:
    import re
    d = dt.datetime.fromtimestamp(report["start"]).strftime("%Y-%m-%d")
    e = dt.datetime.fromtimestamp(report["end"]).strftime("%Y-%m-%d")
    span = d if d == e else f"{d} to {e}"
    subj = f" {report['subject']}" if report.get("subject") else ""
    name = re.sub(r"[^A-Za-z0-9 ._-]", "", f"PageForce {report['title']}{subj} {span}").replace("&", "and")
    return re.sub(r"\s+", " ", name).strip() + ".pdf"


def fingerprint(report: dict) -> str:
    body = json.dumps({k: report[k] for k in ("title", "period", "subject", "summary", "sections", "church")},
                      sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


# --------------------------------------------------------------------- PDF
MIDNIGHT, ORANGE, SKY, SLATE, CLOUD = "#0F172A", "#F97316", "#38BDF8", "#334155", "#F1F5F9"
ALERT, SUCCESS = "#EF4444", "#22C55E"
_fonts_done = False


def _fonts():
    global _fonts_done
    if _fonts_done:
        return
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    for name, f in [("Inter", "Inter-Regular.ttf"), ("Inter-SemiBold", "Inter-SemiBold.ttf"),
                    ("SpaceGrotesk", "SpaceGrotesk-Bold.ttf"), ("Mono", "JetBrainsMono-Regular.ttf")]:
        pdfmetrics.registerFont(TTFont(name, str(ASSETS / f)))
    from reportlab.lib.fonts import addMapping
    addMapping("Inter", 0, 0, "Inter")
    addMapping("Inter", 1, 0, "Inter-SemiBold")
    _fonts_done = True


def pdf(report: dict, *, generated_by: str = "PageForce Hub", seal: str = "",
        extra_pages=None) -> tuple[bytes, str]:
    """Print a built report. Returns (pdf bytes, fingerprint)."""
    _fonts()
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (BaseDocTemplate, Frame, KeepTogether, PageTemplate, Paragraph, Spacer,
                                    Table, TableStyle)
    from xml.sax.saxutils import escape

    fp_ = fingerprint(report)
    W, H = letter
    M = 0.6 * inch
    BAND = 0.78 * inch
    church = (report.get("church") or "").strip()
    gen = dt.datetime.now()
    gen_s = f"{gen.strftime('%B')} {gen.day}, {gen.year} at {gen.strftime('%I:%M %p').lstrip('0')}"

    def C(h):
        return colors.HexColor(h)

    st = {
        "title": ParagraphStyle("t", fontName="SpaceGrotesk", fontSize=22, leading=26, textColor=C(MIDNIGHT)),
        "about": ParagraphStyle("a", fontName="Inter", fontSize=9.5, leading=13, textColor=C(SLATE)),
        "h": ParagraphStyle("h", fontName="SpaceGrotesk", fontSize=13, leading=16, textColor=C(MIDNIGHT),
                            spaceBefore=14, spaceAfter=6),
        "cell": ParagraphStyle("c", fontName="Inter", fontSize=8, leading=10.2, textColor=C(MIDNIGHT),
                               alignment=TA_LEFT),
        "head": ParagraphStyle("hd", fontName="Inter-SemiBold", fontSize=7.5, leading=9.5, textColor=colors.white),
        "note": ParagraphStyle("n", fontName="Inter", fontSize=8, leading=11, textColor=C(SLATE)),
        "k": ParagraphStyle("k", fontName="Inter", fontSize=7.5, leading=9, textColor=C(SLATE)),
        "v": ParagraphStyle("v", fontName="SpaceGrotesk", fontSize=15, leading=18, textColor=C(MIDNIGHT)),
        "vs": ParagraphStyle("vs", fontName="SpaceGrotesk", fontSize=10.5, leading=13, textColor=C(MIDNIGHT)),
        "mono": ParagraphStyle("m", fontName="Mono", fontSize=7, leading=9, textColor=C(SLATE)),
    }

    def P(text, s="cell"):
        return Paragraph(escape(str(text if text is not None else "")).replace("\n", "<br/>"), st[s])

    def chrome(c, doc):
        c.saveState()
        # branded band on every page
        c.setFillColor(C(MIDNIGHT))
        c.rect(0, H - BAND, W, BAND, stroke=0, fill=1)
        c.setFillColor(C(ORANGE))
        c.rect(0, H - BAND - 3, W, 3, stroke=0, fill=1)
        logo_h = 0.36 * inch
        c.drawImage(str(ASSETS / "logo-dark.png"), M, H - BAND / 2 - logo_h / 2, width=logo_h * 900 / 242,
                    height=logo_h, mask="auto")
        c.setFillColor(colors.white)
        if church:
            c.setFont("SpaceGrotesk", 13)
            c.drawRightString(W - M, H - BAND / 2 + 2, church[:60])
            c.setFont("Inter", 8)
            c.setFillColor(C(SKY))
            c.drawRightString(W - M, H - BAND / 2 - 11, report["title"])
        else:
            c.setFont("SpaceGrotesk", 13)
            c.drawRightString(W - M, H - BAND / 2 - 4, report["title"])
        # footer
        c.setStrokeColor(C("#CBD5E1"))
        c.setLineWidth(0.5)
        c.line(M, 0.62 * inch, W - M, 0.62 * inch)
        c.setFont("Inter", 7)
        c.setFillColor(C(SLATE))
        c.drawString(M, 0.45 * inch, f"Generated {gen_s} by {generated_by}")
        c.drawRightString(W - M, 0.45 * inch, f"Page {doc.page}")
        c.setFont("Mono", 6)
        c.drawString(M, 0.32 * inch, f"Report fingerprint {fp_[:32]}" + (f"   Audit seal {seal[:32]}" if seal else ""))
        c.restoreState()

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=letter, leftMargin=M, rightMargin=M, topMargin=BAND + 0.35 * inch,
                          bottomMargin=0.85 * inch, title=f"{report['title']} - {report['period']}",
                          author=church or "PageForce", creator="PageForce Hub")
    frame = Frame(M, doc.bottomMargin, W - 2 * M, H - doc.topMargin - doc.bottomMargin, id="f",
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="p", frames=[frame], onPage=chrome)])
    avail = W - 2 * M
    story = [P(report["title"], "title"), Spacer(1, 4)]
    meta = report["period"] + (f"  ·  {report['subject']}" if report.get("subject") else "")
    story += [Paragraph(f"<font name='Inter-SemiBold' color='{ORANGE}'>{escape(meta)}</font>", st["about"]),
              Spacer(1, 3), P(report["about"], "about"), Spacer(1, 10)]

    if report["summary"]:
        cells = [[P(k, "k"), P(v, "v" if len(str(v)) <= 12 else "vs")] for k, v in report["summary"]]
        per = 4
        rows = []
        for i in range(0, len(cells), per):
            chunk = cells[i:i + per] + [["", ""]] * (per - len(cells[i:i + per]))
            rows.append([Table([[c[1]], [c[0]]], colWidths=[avail / per - 8]) if c[0] else "" for c in chunk])
        t = Table(rows, colWidths=[avail / per] * per)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), C(CLOUD)),
                               ("LINEBELOW", (0, 0), (-1, -1), 2, colors.white),
                               ("LINEAFTER", (0, 0), (-2, -1), 2, colors.white),
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                               ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story.append(t)

    for n in report.get("notes") or []:
        story += [Spacer(1, 6), P(n, "note")]

    for sec in report["sections"]:
        head = [P(sec["title"], "h")]
        if sec.get("note"):
            head.append(P(sec["note"], "note"))
            head.append(Spacer(1, 4))
        if not sec["columns"]:
            if not sec.get("lines"):
                story.append(KeepTogether(head))
                continue
            # writing space (staff notes)
            lines = Table([[""]] * 7, colWidths=[avail], rowHeights=[0.32 * inch] * 7)
            lines.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.5, C("#94A3B8"))]))
            story.append(KeepTogether(head + [lines]))
            continue
        if not sec["rows"]:
            story.append(KeepTogether(head + [P(sec.get("empty") or "Nothing recorded.", "note")]))
            continue
        widths = [w * avail for w in (sec.get("widths") or [1 / len(sec["columns"])] * len(sec["columns"]))]
        data = [[P(c, "head") for c in sec["columns"]]] + [[P(v) for v in row] for row in sec["rows"]]
        t = Table(data, colWidths=widths, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), C(MIDNIGHT)),
                 ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                 ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                 ("LINEBELOW", (0, 1), (-1, -1), 0.4, C("#E2E8F0"))]
        for i in range(1, len(data)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), C("#F8FAFC")))
            row = " ".join(str(v) for v in sec["rows"][i - 1])
            if any(w in row for w in ("No response", "Not delivered", "Emergency", "Security emergency",
                                      "Too many wrong", "disconnected", "Still out", "Low battery")):
                style.append(("LINEBEFORE", (0, i), (0, i), 2.5, C(ALERT)))
        t.setStyle(TableStyle(style))
        story += head[:1] + head[1:] + [t]

    if report.get("signatures"):
        sig = Table([[P("Prepared by (print name)", "k"), P("Role", "k")],
                     ["", ""],
                     [P("Signature", "k"), P("Date", "k")],
                     ["", ""],
                     [P("Reviewed by (print name)", "k"), P("Signature / date", "k")],
                     ["", ""]],
                    colWidths=[avail * 0.6, avail * 0.4], rowHeights=[12, 26, 12, 26, 12, 26])
        sig.setStyle(TableStyle([("LINEBELOW", (0, 1), (-1, 1), 0.6, C(SLATE)),
                                 ("LINEBELOW", (0, 3), (-1, 3), 0.6, C(SLATE)),
                                 ("LINEBELOW", (0, 5), (-1, 5), 0.6, C(SLATE)),
                                 ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                 ("RIGHTPADDING", (0, 0), (-1, -1), 14)]))
        story += [KeepTogether([P("Sign-off", "h"), sig])]

    story += [Spacer(1, 16), P(
        "Times come from the PageForce hub computer's clock. Every event in this report is also kept in the "
        "hub's sealed audit log, where each entry carries a SHA-256 fingerprint of the one before it, so any "
        "later change can be detected. The report fingerprint in the footer identifies this exact report.",
        "note")]
    if extra_pages:
        story += extra_pages(st, P, avail)
    doc.build(story)
    return buf.getvalue(), fp_
