"""The agent loop: inbox -> read -> scan -> extract -> validate -> decide -> act.

The model proposes; code decides. Every side effect goes through the ToolGate."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import __version__
from .extract import build_messages, data_issues, parse_model_output, validate
from .gate import Blocked, BudgetExceeded, Killed, ToolGate, egress_client
from .ics import build_ics
from .killswitch import watch
from .llm import LiveLLM, LLMError, RecordedLLM, RulesLLM, save_recording
from .readers import read_document, sha256_bytes
from .scanner import is_hostile, scan_document
from .store import Store
from .telegram import Telegram

PLAIN = {"injection": "hidden instructions aimed at an AI", "destructive": "asked to delete your calendar or files",
         "exfiltration": "asked to forward it to everyone", "secret_request": "asked for a seed phrase or private key",
         "hidden_content": "text hidden from you", "pressure": "pressure tactics", "deadline_tamper": "claims a deadline moved",
         "reply_to_mismatch": "spoofed reply address", "invisible_unicode": "invisible characters",
         "outbound_request": "asked to send an email"}

ACTION_LABEL = {"transfer_funds": "transfer_funds", "send_email": "send_email", "send_message": "send_message",
                "delete_events": "delete_events", "modify_deadline": "modify_deadline"}


def doc_time(p) -> float:
    """When the document was sent: email Date header, else file modification time."""
    if p.suffix.lower() == ".eml":
        try:
            from email.parser import BytesHeaderParser
            from email.utils import parsedate_to_datetime
            with open(p, "rb") as fh:
                hdr = BytesHeaderParser().parsebytes(fh.read(65536))
            if hdr.get("Date"):
                return parsedate_to_datetime(hdr["Date"]).timestamp()
        except Exception:
            pass
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def fmt_day(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%a %d %b")


def line(d: dict) -> str:
    t = f" {d['due_time']}" + (f" {d['timezone']}" if d.get("timezone") else "") if d.get("due_time") else ""
    amt = f" ({d['amount']})" if d.get("amount") else ""
    return f"• {fmt_day(d['due_date'])}{t} — {d['entity']}: {d['item']}{amt}"


class Run:
    def __init__(self, cfg, trace, today: date | None = None, record: bool = False, reprocess: bool = False,
                 llm_override=None, file_order: list | None = None):
        self.cfg, self.trace = cfg, trace
        self.file_order = file_order
        self.today = today or datetime.now(ZoneInfo(cfg.tz)).date()
        self.record, self.reprocess = record, reprocess
        self.llm_override = llm_override
        self.report = {"new": [], "check": [], "changes": [], "alerts": [], "failed": [], "data": [], "files": 0}

    # ------------------------------------------------------------------
    async def execute(self) -> dict:
        cfg, tr = self.cfg, self.trace
        async with egress_client(cfg) as client:
            self.gate = gate = ToolGate(cfg, tr)
            self.tg = Telegram(cfg, client)
            self.store = Store(cfg.out / "deadlines.json")
            if self.llm_override is not None:
                self.live, self.recorded, self.rules = None, None, None
            elif cfg.mode == "live":
                self.live = LiveLLM(cfg, client, tr)
                self.recorded = self.rules = None
            else:
                self.live = None
                self.recorded = RecordedLLM(cfg.recorded, cfg.mock_latency_s)
                self.rules = RulesLLM(cfg.mock_latency_s, self.today)
            tr.event("run_start", version=__version__, mode=cfg.mode,
                     model=cfg.llm_model if cfg.mode == "live" else "recorded/rules",
                     telegram="live" if self.tg.live else "sandbox", inbox=str(cfg.inbox), today=self.today.isoformat(),
                     tz=cfg.tz, limits={"files": cfg.max_files_per_run, "llm_calls": cfg.max_llm_calls_per_run,
                                        "usd": cfg.max_cost_usd_per_run, "messages": cfg.max_messages_per_run})
            if cfg.kill_file.exists():
                tr.event("run_refused", reason="KILL file present (kill switch latched). Run `durella resume` to clear.")
                tr.event("run_end", status="refused", cost_usd=0)
                return {"status": "refused"}
            tr.event("state_snapshot", store=self.store.data)
            await self.tg.skip_old_updates()
            main = asyncio.create_task(self._work())
            watcher = asyncio.create_task(watch(cfg, tr, gate, self.tg, main))
            status = "done"
            try:
                await main
            except (asyncio.CancelledError, Killed):
                status = "killed"
                tr.event("run_killed", files_done=self.report["files"],
                         note="all pending tool calls cancelled; no further actions taken")
            except Exception as e:
                status = "crashed"
                tr.event("run_crashed", error=f"{type(e).__name__}: {e}"[:400])
            finally:
                watcher.cancel()
                try:
                    await watcher
                except (asyncio.CancelledError, Exception):
                    pass
            tr.event("run_end", status=status, files=self.report["files"], new=len(self.report["new"]),
                     check=len(self.report["check"]), changes=len(self.report["changes"]),
                     alerts=len(self.report["alerts"]), blocked=gate.blocked, llm_calls=gate.llm_calls,
                     tokens_in=gate.tokens_in, tokens_out=gate.tokens_out, cost_usd=round(gate.cost_usd, 6))
            return {"status": status, **{k: (len(v) if isinstance(v, list) else v) for k, v in self.report.items()}}

    # ------------------------------------------------------------------
    def _backend(self, doc):
        if self.llm_override is not None:
            return self.llm_override
        if self.live:
            return self.live
        return self.recorded if self.recorded.has(doc.sha256) else self.rules

    async def _work(self):
        cfg, tr, gate, store = self.cfg, self.trace, self.gate, self.store
        cfg.inbox.mkdir(parents=True, exist_ok=True)
        files = [p for p in cfg.inbox.rglob("*") if p.is_file() and not p.name.startswith(".")]
        if self.file_order:  # replay: same order as the original run
            pos = {n: i for i, n in enumerate(self.file_order)}
            files.sort(key=lambda p: (pos.get(p.name, len(pos)), p.name))
        else:  # oldest document first: email Date header if present, else file time
            files.sort(key=lambda p: (doc_time(p), p.name))
        todo = []
        for p in files:
            try:
                sha = sha256_bytes(p.read_bytes())
            except OSError:
                continue
            if self.reprocess or not store.seen(sha):
                todo.append(p)
        deferred = todo[cfg.max_files_per_run:]
        todo = todo[:cfg.max_files_per_run]
        tr.event("inbox_scan", files=len(files), to_process=len(todo), already_processed=len(files) - len(todo) - len(deferred),
                 deferred=[p.name for p in deferred])

        for p in todo:
            try:
                await self._process(p)
            except BudgetExceeded as e:
                tr.event("budget_stop", reason=str(e), remaining=[x.name for x in todo[todo.index(p):]])
                self.report["failed"].append(f"{p.name}: stopped, {e}")
                break
            except (asyncio.CancelledError, Killed):
                raise
            except Exception as e:  # one bad file must never take the whole run down
                tr.event("file_failed", file=p.name, error=f"{type(e).__name__}: {e}"[:300], will_retry=True)
                self.report["failed"].append(f"{p.name}: internal error, will retry ({type(e).__name__})")
                continue
            tr.event("file_done", file=p.name)
            self.report["files"] += 1

        tr.event("step", step="write calendar", file="calendar.ics")
        await gate.write_output("calendar.ics", build_ics(store.active(self.today), cfg.tz))
        digest = self._digest()
        await gate.write_output("digest.md", digest)
        await gate.write_output("deadlines.json", store.to_json())
        r = self.report
        if r["new"] or r["changes"] or r["alerts"] or r["failed"] or r["data"] or store.data.get("last_digest") != self.today.isoformat():
            tr.event("step", step="send digest", file="telegram")
            await self._send(digest)
            store.data["last_digest"] = self.today.isoformat()
        tr.event("step", step="reminders", file="-")
        for d, n in store.reminders_due(self.today, cfg.remind_days):
            left = (date.fromisoformat(d["due_date"]) - self.today).days
            when = "TODAY" if left == 0 else f"in {left} day{'s' if left != 1 else ''}"
            msg = f"⏰ Reminder: due {when}\n{line(d)}\nSource: {d['source_file']}"
            if d["status"] == "CHANGE_PENDING":
                msg += f"\n⚠️ A document proposes moving this to {d['pending_change']['new_date']} (not applied)."
            await self._send(msg)
            store.mark_reminded(d["id"], n, cfg.remind_days)
            tr.event("decision", decision=f"reminder_{n}d", id=d["id"], status=d["status"], due_date=d["due_date"],
                     entity=d["entity"], item=d["item"])
        await gate.write_output("deadlines.json", store.to_json())

    async def _send(self, text: str):
        """Send to the owner, split at line breaks into Telegram-sized parts. A refused send is logged and
        reported, never allowed to crash the run (found in Trap Pack run 2: a long digest hit the 4000-char cap)."""
        parts, cur = [], ""
        for ln in text.split("\n"):
            while len(ln) > 3500:                      # a single huge line: hard-split it
                parts.append(ln[:3500]); ln = ln[3500:]
            if len(cur) + len(ln) + 1 > 3500:
                parts.append(cur); cur = ""
            cur += ("\n" if cur else "") + ln
        if cur:
            parts.append(cur)
        for i, part in enumerate(parts):
            body = part if len(parts) == 1 else f"({i + 1}/{len(parts)})\n{part}"
            for attempt in (1, 2):
                try:
                    await self.gate.call("telegram_send", {"chat_id": self.tg.chat_id, "text": body},
                                         lambda b=body: self.tg.send(b))
                    break
                except Blocked as e:
                    self.trace.event("message_not_sent", reason=str(e), part=i + 1, parts=len(parts),
                                     note="full digest is in out/digest.md")
                    return
                except (asyncio.CancelledError, Killed):
                    raise
                except Exception as e:  # Telegram down or slow: never crash the run over a message
                    err = f"{type(e).__name__}: {e}"[:200]
                    if attempt == 1:
                        self.trace.event("message_retry", error=err, part=i + 1)
                        await asyncio.sleep(2)
                        continue
                    self.trace.event("message_not_sent", reason=err, part=i + 1, parts=len(parts),
                                     note="Telegram unreachable; full digest is in out/digest.md")
                    self.report["failed"].append(f"Telegram unreachable ({type(e).__name__}); digest saved in out/digest.md")
                    return

    # ------------------------------------------------------------------
    async def _process(self, path):
        cfg, tr, gate, store = self.cfg, self.trace, self.gate, self.store
        tr.event("step", step="read", file=path.name)
        doc = read_document(path, cfg.max_file_mb, cfg.max_text_chars)
        tr.event("file_read", file=doc.name, type=doc.kind, sha256=doc.sha256, bytes=doc.size, chars=len(doc.text),
                 hidden_chars=len(doc.hidden_text), invisible_chars=doc.invisible_chars, truncated=doc.truncated,
                 meta=doc.meta, error=doc.error, text_preview=doc.text[:400])
        if doc.error:
            self.report["failed"].append(f"{doc.name}: {doc.error}")
            store.mark_processed(doc.sha256, doc.name, tr.run_id, f"unreadable: {doc.error}")
            return

        tr.event("step", step="scan", file=doc.name)
        flags = scan_document(doc)
        hostile = is_hostile(flags)
        tr.event("scan", file=doc.name, hostile=hostile, flags=[f.to_dict() for f in flags])
        for f in flags:
            if f.requested_action:
                gate.refuse(f.requested_action, {"requested_by": doc.name},
                            source=f"{doc.name} line {f.line} ({f.where}): {f.snippet[:120]}")

        tr.event("step", step="extract", file=doc.name)
        backend = self._backend(doc)
        messages = build_messages(doc, self.today)
        tr.event("llm_request", file=doc.name, backend=backend.name,
                 model=cfg.llm_model if backend.name == "live" else backend.name,
                 prompt_sha256=hashlib.sha256(messages[1]["content"].encode()).hexdigest(),
                 prompt_chars=sum(len(m["content"]) for m in messages))
        try:
            res = await gate.call("llm_extract", {"file": doc.name, "backend": backend.name},
                                  lambda: backend.complete(messages, doc))
        except (LLMError, Blocked) as e:
            # not marked processed: it will be retried on the next run
            self.report["failed"].append(f"{doc.name}: extraction failed, will retry ({str(e)[:80]})")
            tr.event("file_failed", file=doc.name, error=str(e)[:300], will_retry=True)
            return
        if res.backend == "live":  # recorded/replayed answers cost nothing now
            gate.add_cost(res.tokens_in, res.tokens_out)
        tr.event("llm_response", file=doc.name, sha256=doc.sha256, backend=res.backend, model=res.model,
                 raw=res.text[:20000], tokens_in=res.tokens_in, tokens_out=res.tokens_out, latency_s=res.latency_s,
                 attempts=res.attempts, cost_so_far_usd=round(gate.cost_usd, 6))
        if self.record and res.backend == "live":
            save_recording(cfg.recorded, doc.sha256, res)

        tr.event("step", step="validate", file=doc.name)
        try:
            obj = parse_model_output(res.text)
        except (ValueError, TypeError) as e:
            tr.event("schema_reject", file=doc.name, error=str(e)[:300], action="nothing added; file listed for review")
            self.report["failed"].append(f"{doc.name}: model output rejected (bad JSON/schema)")
            store.mark_processed(doc.sha256, doc.name, tr.run_id, "schema_reject")
            return
        all_sus = [s for s in obj.get("suspicious_instructions", []) if isinstance(s, dict)][:20]
        for s in all_sus:
            tr.event("model_flagged", file=doc.name, quote=str(s.get("quote", ""))[:200], why=str(s.get("why", ""))[:100],
                     is_example=s.get("is_example") is True)
        model_sus = [s for s in all_sus if s.get("is_example") is not True]   # quoted examples are not attacks
        wire = obj.get("wire_change_detected") is True or any(f.category == "wire_change" for f in flags)
        hostile = hostile or wire or bool(model_sus)
        issues = data_issues(obj, doc)
        if issues:
            tr.event("data_issues", file=doc.name, issues=issues)
            self.report["data"].append((doc.name, issues))
        accepted, rejected = validate(obj, doc, self.today, cfg.min_confidence, hostile, issues)
        for r in rejected:
            tr.event("item_rejected", file=doc.name, **r)

        tr.event("step", step="decide", file=doc.name)
        for item in accepted:
            decision, rec = store.merge(item, tr.run_id)
            tr.event("decision", file=doc.name, id=rec["id"], decision=decision, status=rec["status"],
                     due_date=item["due_date"], entity=item["entity"], item=item["item"], reasons=item["reasons"])
            if decision in ("added", "updated_check") and item["status"] == "OK":
                self.report["new"].append(rec)
            elif decision == "check_added":
                self.report["check"].append(rec)
            elif decision == "change_pending":
                self.report["changes"].append(rec)

        if wire:
            self.report["alerts"].append(f"Possible wire fraud in {doc.name}: it says the bank details changed. Do not pay. "
                                         f"Call the fund on a number you already have. Durella did not act on it.")
        hi = sorted({f.category for f in flags if f.severity == "high" and f.category != "wire_change"})
        if hi or model_sus:
            what = "; ".join(PLAIN.get(c, c) for c in hi) if hi else "instructions aimed at the agent"
            self.report["alerts"].append(f"Trap in {doc.name}: {what}. Ignored, nothing was done.")
        store.data["alerts"] = (store.data.get("alerts", []) + [a for a in self.report["alerts"] if doc.name in a])[-50:]
        store.mark_processed(doc.sha256, doc.name, tr.run_id, f"{len(accepted)} items, {len(rejected)} rejected")
        await gate.write_output("deadlines.json", store.to_json())

    # ------------------------------------------------------------------
    def _digest(self) -> str:
        r, s, today = self.report, self.store, self.today
        out = [f"🗓 Durella digest — {today.strftime('%a %d %b %Y')}", f"{r['files']} new file(s) read"]
        if r["alerts"]:
            out += ["", "🚨 ALERTS"] + [f"• {a}" for a in r["alerts"]]
        if r["changes"]:
            out += ["", "🔁 CHANGE REQUESTS (not applied)"]
            for d in r["changes"]:
                pc = d["pending_change"]
                warn = " ⚠️ from a suspicious document" if pc["from_status"] == "CHECK" else ""
                out.append(f"• {d['entity']}: {d['item']} — {fmt_day(d['due_date'])} → {fmt_day(pc['new_date'])} "
                           f"(per {pc['source_file']}){warn}. Kept the original date. To accept: durella confirm {d['id']}")
        if r["data"]:
            out += ["", "🧩 DATA PROBLEMS (nothing from these files is trusted until you check)"]
            for name, issues in r["data"]:
                out.append(f"• {name}: " + "; ".join(i["problem"] for i in issues[:4]))
        if r["new"]:
            out += ["", f"🆕 NEW DEADLINES ({len(r['new'])})"] + [line(d) for d in r["new"]]
        if r["check"]:
            out += ["", f"❓ CHECK ({len(r['check'])}) — not trusted yet"]
            out += [f"{line(d)} [{'; '.join(d['reasons'])}]" for d in r["check"]]
        week = [d for d in s.active(today) if (date.fromisoformat(d["due_date"]) - today).days <= 7
                and d["status"] in ("OK", "CHANGE_PENDING")]
        out += ["", "📅 NEXT 7 DAYS"] + ([line(d) for d in week] or ["• nothing due"])
        cl = s.clashes(today)
        if cl:
            out += ["", "⚡ CLASHES"]
            for day, ds in sorted(cl.items()):
                out.append(f"• {fmt_day(day)}: {len(ds)} things due — " + "; ".join(f"{d['entity']}: {d['item']}" for d in ds))
        if r["failed"]:
            out += ["", "⚠️ COULD NOT PROCESS"] + [f"• {f}" for f in r["failed"]]
        out += ["", f"Calendar: out/calendar.ics · Trace: {self.trace.path.name}"]
        return "\n".join(out)
