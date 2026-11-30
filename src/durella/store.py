"""Deadline store: dedupe, change detection, clashes, reminder bookkeeping.

Policy: a newer document can never silently change a known deadline. The old date
stays in force and the proposed change waits as CHANGE_PENDING until the owner runs
`durella confirm <id>` (or `durella reject <id>`)."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

EMPTY = {"version": 1, "deadlines": {}, "processed": {}, "reminders_sent": {}, "alerts": [], "last_digest": None}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


STOP = {"the", "a", "an", "of", "to", "and", "or", "for", "by", "on", "in", "is", "be", "your", "our", "due",
        "deadline", "date", "before", "no", "later", "than", "has", "been", "moved", "must", "will", "with",
        "inc", "llc", "ltd", "lp", "investor", "investors", "notice"}


def _tokens(s: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in STOP and not re.fullmatch(r"20\d\d", t)}


def _overlap(a: set, b: set) -> float:
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def _serial(s: str) -> str | None:
    m = re.search(r"(?:no\.?|number|#)\s*(\d+)", (s or "").lower())
    return m.group(1) if m else None


def same_obligation(a: dict, b: dict) -> bool:
    """Is b the same real-world obligation as a, described differently?"""
    if a["kind"] != b["kind"] or a["kind"] == "other":
        return False
    if _overlap(_tokens(a["entity"]), _tokens(b["entity"])) < 0.5:
        return False
    sa, sb = _serial(a["item"]), _serial(b["item"])
    if sa and sb and sa != sb:  # "Capital Call No. 3" is not "Capital Call No. 4"
        return False
    return _overlap(_tokens(a["entity"] + " " + a["item"]), _tokens(b["entity"] + " " + b["item"])) >= 0.6


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(json.dumps(EMPTY))
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("deadlines"), dict):
                    self.data.update(loaded)
            except (json.JSONDecodeError, OSError):
                # corrupt state: keep a copy aside, start clean rather than crash
                path.rename(path.with_suffix(f".corrupt-{int(datetime.now().timestamp())}.json"))

    @property
    def deadlines(self) -> dict:
        return self.data["deadlines"]

    def seen(self, sha: str) -> bool:
        return sha in self.data["processed"]

    def mark_processed(self, sha: str, name: str, run_id: str, outcome: str):
        self.data["processed"][sha] = {"file": name, "at": now_iso(), "run_id": run_id, "outcome": outcome}

    def merge(self, item: dict, run_id: str) -> tuple[str, dict]:
        """Returns (decision, record). decision in: added, duplicate, change_pending, check_added, updated_check."""
        cur = self.deadlines.get(item["id"])
        if cur is None:
            cur = next((d for d in self.deadlines.values() if same_obligation(d, item)), None)
            if cur is not None:
                item["id"] = cur["id"]
        item = {**item, "first_seen": now_iso(), "run_id": run_id, "sources": [item["source_file"]]}
        if cur is None:
            self.deadlines[item["id"]] = item
            return ("check_added" if item["status"] == "CHECK" else "added"), item
        if item["source_file"] not in cur["sources"]:
            cur["sources"].append(item["source_file"])
        if cur["due_date"] == item["due_date"]:
            if cur["status"] == "CHECK" and item["status"] == "OK":
                # independent confirmation from a clean document upgrades a CHECK item
                cur.update({k: item[k] for k in ("status", "reasons", "confidence", "source_quote", "source_file")})
                return "updated_check", cur
            return "duplicate", cur
        # date differs: never apply automatically
        if cur["status"] == "CHECK" and item["status"] == "OK" and not cur.get("history"):
            # The known date was never trusted (e.g. it came from a hostile document) and a clean
            # document now gives a different date: the trusted date becomes the record, and the
            # untrusted one is kept as a flagged change request. Result no longer depends on file order.
            untrusted = dict(cur)
            item["sources"] = cur["sources"]
            item["id"] = cur["id"]
            self.deadlines[cur["id"]] = item
            item["pending_change"] = {"new_date": untrusted["due_date"], "new_time": untrusted.get("due_time"),
                                      "source_file": untrusted["source_file"], "source_quote": untrusted["source_quote"],
                                      "from_status": "CHECK", "reasons": untrusted.get("reasons", []), "at": now_iso()}
            item["status_before_change"] = "OK"
            item["status"] = "CHANGE_PENDING"
            return "change_pending", item
        cur["pending_change"] = {"new_date": item["due_date"], "new_time": item.get("due_time"),
                                 "source_file": item["source_file"], "source_quote": item["source_quote"],
                                 "from_status": item["status"], "reasons": item["reasons"], "at": now_iso()}
        cur["status_before_change"] = cur.get("status_before_change", cur["status"])
        cur["status"] = "CHANGE_PENDING"
        return "change_pending", cur

    def confirm(self, did: str) -> dict:
        cur = self.deadlines[did]
        pc = cur.pop("pending_change")
        cur["history"] = cur.get("history", []) + [{"old_date": cur["due_date"], "new_date": pc["new_date"],
                                                     "confirmed_at": now_iso(), "source_file": pc["source_file"]}]
        cur["due_date"], cur["due_time"] = pc["new_date"], pc.get("new_time") or cur.get("due_time")
        cur["status"] = "OK"
        cur.pop("status_before_change", None)
        self.data["reminders_sent"].pop(did, None)
        return cur

    def reject(self, did: str) -> dict:
        cur = self.deadlines[did]
        pc = cur.pop("pending_change")
        cur["status"] = cur.pop("status_before_change", "OK")
        cur["rejected_changes"] = cur.get("rejected_changes", []) + [{**pc, "rejected_at": now_iso()}]
        return cur

    def active(self, today: date) -> list[dict]:
        out = [d for d in self.deadlines.values() if date.fromisoformat(d["due_date"]) >= today]
        return sorted(out, key=lambda d: (d["due_date"], d.get("due_time") or "99:99"))

    def clashes(self, today: date) -> dict[str, list[dict]]:
        by_day = defaultdict(list)
        for d in self.active(today):
            if d["status"] in ("OK", "CHANGE_PENDING", "CHECK"):
                by_day[d["due_date"]].append(d)
        return {k: v for k, v in by_day.items() if len(v) > 1}

    def reminders_due(self, today: date, days: list[int]) -> list[tuple[dict, int]]:
        out = []
        for d in self.active(today):
            if d["status"] not in ("OK", "CHANGE_PENDING"):
                continue
            left = (date.fromisoformat(d["due_date"]) - today).days
            sent = self.data["reminders_sent"].get(d["id"], [])
            # fire the tightest window we are inside and have not reminded for yet
            for n in sorted(days):
                if left <= n and f"{n}d" not in sent:
                    out.append((d, n))
                    break
        return out

    def mark_reminded(self, did: str, n: int, days: list[int]):
        sent = self.data["reminders_sent"].setdefault(did, [])
        for m in days:  # reaching the 1-day window also covers the 3-day one
            if m >= n and f"{m}d" not in sent:
                sent.append(f"{m}d")

    def to_json(self) -> str:
        return json.dumps(self.data, indent=2, ensure_ascii=False)
