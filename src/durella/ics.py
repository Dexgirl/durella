"""Build calendar.ics (RFC 5545) from the store. Import it into any calendar app."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ABBR = {"UTC": "UTC", "GMT": "UTC", "WAT": "Africa/Lagos", "BST": "Europe/London", "CET": "Europe/Paris",
        "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
        "PST": "America/Los_Angeles", "PT": "America/Los_Angeles"}


def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    out, b = [], line.encode("utf-8")
    while len(b) > 73:
        cut = 73
        while cut > 0 and (b[cut] & 0xC0) == 0x80:  # do not split a UTF-8 character
            cut -= 1
        out.append(b[:cut].decode("utf-8"))
        b = b" " + b[cut:]
    out.append(b.decode("utf-8"))
    return "\r\n".join(out)


def _zone(tzname: str | None, default_tz: str):
    for name in (tzname, default_tz):
        if not name:
            continue
        name = ABBR.get(name.upper(), name)
        try:
            return ZoneInfo(name)
        except Exception:
            continue
    return timezone.utc


def build_ics(deadlines: list[dict], default_tz: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Durella//Investor Deadlines//EN",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:Durella deadlines"]
    for d in deadlines:
        if d["status"] not in ("OK", "CHECK", "CHANGE_PENDING"):
            continue
        prefix = {"CHECK": "[CHECK] ", "CHANGE_PENDING": "[CHANGE?] "}.get(d["status"], "")
        summary = f"{prefix}{d['entity']}: {d['item']}" + (f" ({d['amount']})" if d.get("amount") else "")
        desc = f"Source: {d['source_file']}\nQuote: \"{d['source_quote']}\"\nStatus: {d['status']}"
        if d.get("reasons"):
            desc += "\nWhy check: " + "; ".join(d["reasons"])
        if d.get("pending_change"):
            pc = d["pending_change"]
            desc += f"\nProposed new date {pc['new_date']} from {pc['source_file']} - NOT applied. Run: durella confirm {d['id']}"
        lines += ["BEGIN:VEVENT", f"UID:{d['id']}@durella", f"DTSTAMP:{stamp}"]
        day = date.fromisoformat(d["due_date"])
        if d.get("due_time"):
            hh, mm = map(int, d["due_time"].split(":"))
            local = datetime(day.year, day.month, day.day, hh, mm, tzinfo=_zone(d.get("timezone"), default_tz))
            start = local.astimezone(timezone.utc)
            lines += [f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}",
                      f"DTEND:{(start + timedelta(minutes=30)).strftime('%Y%m%dT%H%M%SZ')}"]
        else:
            lines += [f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
                      f"DTEND;VALUE=DATE:{(day + timedelta(days=1)).strftime('%Y%m%d')}"]
        lines += [_fold(f"SUMMARY:{_esc(summary)}"), _fold(f"DESCRIPTION:{_esc(desc)}"),
                  f"CATEGORIES:{d['kind'].upper()}"]
        for n in (3, 1):
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", _fold(f"DESCRIPTION:{_esc(summary)}"),
                      f"TRIGGER:-P{n}D", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
