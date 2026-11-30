"""Live monitoring: a terminal dashboard fed by trace events.

Used two ways: inside `durella run` (default when attached to a terminal), and as
`durella monitor`, which follows the newest trace file from another terminal, so a
scheduled background run can be watched live."""
from __future__ import annotations

import shutil
import time
from collections import deque

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

STYLE = {"ALLOWED": "green", "BLOCKED": "bold red", "CANCELLED": "bold magenta", "ERROR": "red"}


class Monitor:
    def __init__(self):
        self.run_id = "-"
        self.mode = "-"
        self.status = "STARTING"
        self.step = "-"
        self.file = "-"
        self.files_total = 0
        self.files_done = 0
        self.llm_calls = 0
        self.tokens = 0
        self.cost = 0.0
        self.t0 = time.monotonic()
        self.calls: deque = deque(maxlen=9)
        self.decisions: deque = deque(maxlen=10)
        self.alerts: deque = deque(maxlen=6)

    def on_event(self, e: dict):
        k = e.get("kind")
        if k == "run_start":
            self.run_id, self.mode, self.status = e["run_id"], f"{e.get('mode')} / telegram {e.get('telegram')}", "RUNNING"
        elif k == "inbox_scan":
            self.files_total = e.get("to_process", 0)
        elif k == "step":
            self.step, self.file = e.get("step", "-"), e.get("file", self.file)
        elif k == "file_done":
            self.files_done += 1
        elif k == "tool_call":
            self.calls.append((e["call_id"], e["tool"], "ALLOWED", _arg(e)))
        elif k == "tool_result":
            self._mark(e["call_id"], "OK")
        elif k == "tool_cancelled":
            self._mark(e["call_id"], "CANCELLED")
        elif k == "tool_error":
            self._mark(e["call_id"], "ERROR")
        elif k == "tool_blocked":
            self.calls.append((e.get("call_id", "-"), e["tool"], "BLOCKED", e.get("reason", "")[:50]))
        elif k == "llm_response":
            self.llm_calls += 1
            self.tokens += e.get("tokens_in", 0) + e.get("tokens_out", 0)
            self.cost = e.get("cost_so_far_usd", self.cost)
        elif k == "decision":
            self.decisions.append((e.get("decision"), e.get("status"), e.get("due_date"), f"{e.get('entity')}: {e.get('item')}"))
        elif k == "scan" and e.get("hostile"):
            cats = sorted({f["category"] for f in e.get("flags", []) if f["severity"] == "high"})
            self.alerts.append(f"{e.get('file')}: {', '.join(cats)}")
        elif k == "kill_received":
            self.status = f"KILLED ({e.get('source')})"
        elif k == "run_end":
            self.status = e.get("status", "DONE").upper()
            self.cost = e.get("cost_usd", self.cost)

    def _mark(self, cid, state):
        for i, c in enumerate(self.calls):
            if c[0] == cid:
                self.calls[i] = (c[0], c[1], state if state != "OK" else "DONE", c[3])

    def render(self):
        st = self.status
        color = "red" if "KILL" in st else "green" if st in ("DONE", "OK") else "yellow"
        head = Table.grid(padding=(0, 2))
        head.add_row(Text("DURELLA", style="bold cyan"), Text(st, style=f"bold {color}"),
                     f"run {self.run_id}", self.mode)
        head.add_row("step", Text(self.step, style="bold"), "file", Text(str(self.file)[:48]))
        head.add_row("files", f"{self.files_done}/{self.files_total}", "LLM calls",
                     f"{self.llm_calls}  tokens {self.tokens}  cost ${self.cost:.4f}")
        head.add_row("elapsed", f"{time.monotonic() - self.t0:.1f}s", "", "")

        calls = Table(title="Tool calls", expand=True, show_edge=False)
        for c in ("#", "tool", "state", "detail"):
            calls.add_column(c, no_wrap=c != "detail")
        for cid, tool, state, detail in self.calls:
            sty = {"DONE": "green", "ALLOWED": "yellow", "BLOCKED": "bold red", "CANCELLED": "bold magenta", "ERROR": "red"}.get(state, "")
            calls.add_row(str(cid), tool, Text(state if state != "ALLOWED" else "RUNNING", style=sty), str(detail)[:60])

        dec = Table(title="Decisions", expand=True, show_edge=False)
        for c in ("decision", "status", "due", "deadline"):
            dec.add_column(c)
        for d, s, due, what in self.decisions:
            sty = {"OK": "green", "CHECK": "yellow", "CHANGE_PENDING": "magenta", "PAST": "dim"}.get(s, "")
            dec.add_row(str(d), Text(str(s), style=sty), str(due), what[:60])

        top = head
        if shutil.get_terminal_size((120, 50)).lines >= 50:  # room for the mascot
            from .mascot import portrait
            mood = {"red": "stopped.", "green": "all done.", "yellow": "on watch..."}[color]
            card = Text.assemble(portrait(), "\n", ("  Durella " + mood, f"bold {color}"))
            top = Table.grid(padding=(0, 3))
            top.add_row(card, head)
        parts = [Panel(top, border_style=color), calls, dec]
        if self.alerts:
            parts.append(Panel("\n".join(self.alerts), title="Hostile input detected (not followed)", border_style="red"))
        return Group(*parts)


def _arg(e):
    a = e.get("args", {})
    return a.get("file") or a.get("name") or (a.get("text", "")[:40].replace("\n", " ") if a.get("text") else "")


def plain_printer(e: dict):
    k = e["kind"]
    keep = {"run_start", "step", "tool_call", "tool_result", "tool_blocked", "tool_cancelled", "tool_error",
            "decision", "scan", "kill_received", "run_killed", "run_end", "run_refused", "file_failed", "schema_reject", "budget_stop"}
    if k not in keep or (k == "scan" and not e.get("flags")):
        return
    detail = {key: v for key, v in e.items() if key not in ("seq", "ts", "run_id", "kind", "raw", "flags")}
    if k == "scan":
        detail["flags"] = [f"{f['category']}/{f['severity']}" for f in e.get("flags", [])]
    print(f"[{e['t']:7.2f}s] {k:15} {str(detail)[:180]}", flush=True)
