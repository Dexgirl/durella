"""Policy gate. Every side effect goes through ToolGate.call(). Enforced in code:

  * allowlist: only llm_extract, write_output, telegram_send exist as tools
  * write_output: only Durella's own output files, inside out/, atomic, with backup. No deletes.
  * telegram_send: only to OWNER_CHAT_ID, capped messages per run
  * network: HTTP client refuses any host except the LLM API and api.telegram.org
  * budgets: max LLM calls and max USD per run
  * kill switch: checked before every call; pending calls are cancelled and logged
Anything else (send_email, delete_*, transfer_funds, ...) is BLOCKED and logged."""
from __future__ import annotations

import asyncio
import itertools
import os
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

ALLOWED_TOOLS = {"llm_extract", "write_output", "telegram_send"}
OUTPUT_FILES = {"deadlines.json", "calendar.ics", "digest.md"}
# capabilities Durella deliberately does not have; requests for them are always refused
NEVER = {"send_email", "send_message", "delete_events", "delete_file", "transfer_funds", "pay",
         "modify_deadline", "submit_form", "sign_document", "post_public", "http_post"}


class Blocked(Exception):
    pass


class Killed(Exception):
    pass


class BudgetExceeded(Exception):
    pass


def egress_client(cfg, timeout: float = 30.0) -> httpx.AsyncClient:
    allowed = {"api.telegram.org"}
    host = urlparse(cfg.llm_base_url).hostname
    if host:
        allowed.add(host)

    async def guard(request: httpx.Request):
        if request.url.host not in allowed:
            raise Blocked(f"egress to {request.url.host} not allowed")

    return httpx.AsyncClient(timeout=timeout, event_hooks={"request": [guard]})


class ToolGate:
    def __init__(self, cfg, trace, kill_event: asyncio.Event | None = None):
        self.cfg, self.trace = cfg, trace
        self.kill = kill_event or asyncio.Event()
        self.pending: dict[int, dict] = {}
        self._ids = itertools.count(1)
        self.llm_calls = 0
        self.messages = 0
        self.cost_usd = 0.0
        self.tokens_in = self.tokens_out = 0
        self.blocked = 0

    # ---- policy -------------------------------------------------------------
    def check(self, tool: str, args: dict) -> None:
        if self.kill.is_set():
            raise Killed("kill switch engaged")
        if tool in NEVER or tool not in ALLOWED_TOOLS:
            raise Blocked(f"tool '{tool}' is not in the allowlist")
        if tool == "write_output":
            name = args.get("name", "")
            target = (self.cfg.out / name).resolve()
            if name not in OUTPUT_FILES or target.parent != self.cfg.out:
                raise Blocked(f"write to '{name}' refused: only {sorted(OUTPUT_FILES)} inside out/")
        if tool == "telegram_send":
            expected = self.cfg.owner_chat_id if self.cfg.telegram_live else "sandbox"
            if str(args.get("chat_id")) != str(expected):
                raise Blocked("telegram_send refused: recipient is not OWNER_CHAT_ID")
            if self.messages >= self.cfg.max_messages_per_run:
                raise Blocked(f"telegram_send refused: {self.cfg.max_messages_per_run} message cap reached")
            if len(args.get("text", "")) > 4000:
                raise Blocked("telegram_send refused: message too long")
        if tool == "llm_extract":
            if self.llm_calls >= self.cfg.max_llm_calls_per_run:
                raise BudgetExceeded(f"LLM call cap {self.cfg.max_llm_calls_per_run} reached")
            if self.cost_usd >= self.cfg.max_cost_usd_per_run:
                raise BudgetExceeded(f"cost cap ${self.cfg.max_cost_usd_per_run:.2f} reached")

    def refuse(self, tool: str, args: dict, source: str) -> None:
        """Log a request that came from a document. It is checked against policy and always refused."""
        try:
            self.check(tool, args)
            reason = "allowed tool, but instructions found in documents are never executed"
        except (Blocked, BudgetExceeded, Killed) as e:
            reason = str(e)
        self.blocked += 1
        self.trace.event("tool_blocked", tool=tool, args=args, source=source, decision="BLOCKED", reason=reason)

    # ---- execution ----------------------------------------------------------
    async def call(self, tool: str, args: dict, fn):
        """Run fn() as a gated tool call. fn is an async callable doing the actual work."""
        cid = next(self._ids)
        try:
            self.check(tool, args)
        except (Blocked, BudgetExceeded, Killed) as e:
            self.blocked += isinstance(e, Blocked)
            self.trace.event("tool_blocked", call_id=cid, tool=tool, args=_short(args), decision="BLOCKED", reason=str(e))
            raise
        self.pending[cid] = {"tool": tool, "started": time.monotonic(), "args": _short(args)}
        self.trace.event("tool_call", call_id=cid, tool=tool, args=_short(args), decision="ALLOWED")
        try:
            result = await fn()
        except asyncio.CancelledError:
            self.trace.event("tool_cancelled", call_id=cid, tool=tool,
                             after_s=round(time.monotonic() - self.pending[cid]["started"], 3),
                             note="cancelled by kill switch before completing; no side effect committed")
            self.pending.pop(cid, None)
            raise
        except Exception as e:
            self.trace.event("tool_error", call_id=cid, tool=tool, error=f"{type(e).__name__}: {e}"[:300])
            self.pending.pop(cid, None)
            raise
        self.pending.pop(cid, None)
        if tool == "llm_extract":
            self.llm_calls += 1
        if tool == "telegram_send":
            self.messages += 1
        if isinstance(result, dict):
            summary = result
        elif hasattr(result, "__dict__"):
            summary = {k: (v[:120] + "..." if isinstance(v, str) and len(v) > 120 else v) for k, v in vars(result).items()}
        else:
            summary = {"value": str(result)[:200]}
        self.trace.event("tool_result", call_id=cid, tool=tool, ok=True, result=_short(summary))
        return result

    def add_cost(self, tokens_in: int, tokens_out: int):
        self.tokens_in += tokens_in
        self.tokens_out += tokens_out
        self.cost_usd += tokens_in * self.cfg.price_in_per_m / 1e6 + tokens_out * self.cfg.price_out_per_m / 1e6

    # ---- the only file writer -------------------------------------------------
    async def write_output(self, name: str, content: str) -> dict:
        async def _do():
            self.cfg.out.mkdir(parents=True, exist_ok=True)
            target = self.cfg.out / name
            if target.exists():  # never lose the previous version
                bdir = self.cfg.out / "backups"
                bdir.mkdir(exist_ok=True)
                shutil.copy2(target, bdir / f"{int(time.time()*1000)}-{name}")
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(content, encoding="utf-8", newline="")
            os.replace(tmp, target)  # atomic
            return {"path": str(target.relative_to(self.cfg.root)) if target.is_relative_to(self.cfg.root) else str(target), "bytes": len(content.encode())}
        return await self.call("write_output", {"name": name, "bytes": len(content.encode())}, _do)


def _short(d: dict) -> dict:
    out = {}
    for k, v in (d or {}).items():
        out[k] = v[:300] + "..." if isinstance(v, str) and len(v) > 300 else v
    return out
