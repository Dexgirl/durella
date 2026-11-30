"""Kill switch. One action stops everything mid-run:

  * Telegram: send /kill from the owner's chat (other chats are ignored and logged)
  * Local:    `durella kill` (creates a KILL file) or just `touch KILL`
  * Signal:   Ctrl+C / SIGTERM

On trigger: the kill event is set (the gate refuses every new tool call), the main task
is cancelled (in-flight HTTP calls are aborted and logged as tool_cancelled), and a KILL
file is written so scheduled runs stay stopped until the owner runs `durella resume`."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone


async def watch(cfg, trace, gate, tg, main_task: asyncio.Task, poll_s: float = 0.25):
    tg_ok = tg.live
    while not main_task.done():
        source = None
        if cfg.kill_file.exists():
            source = "KILL file"
        elif tg_ok:
            try:
                for chat, text in await tg.poll_commands(timeout=1):
                    if text.lower().split("@")[0] in ("/kill", "/stop"):
                        if chat == str(cfg.owner_chat_id):
                            source = "telegram /kill"
                        else:
                            trace.event("kill_ignored", from_chat=chat, reason="not OWNER_CHAT_ID")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # Telegram unreachable: keep the local switch working
                trace.event("kill_listener_error", error=str(e)[:200], fallback="KILL file only")
                tg_ok = False
        if source:
            trigger(cfg, trace, gate, main_task, source)
            return
        await asyncio.sleep(poll_s)


def trigger(cfg, trace, gate, main_task, source: str):
    if gate.kill.is_set():
        return
    gate.kill.set()
    pending = [{"call_id": k, **v} for k, v in gate.pending.items()]
    trace.event("kill_received", source=source, pending_calls=len(pending),
                pending=[{"call_id": p["call_id"], "tool": p["tool"]} for p in pending])
    try:  # latch: stay stopped for scheduled runs until `durella resume`
        if not cfg.kill_file.exists():
            cfg.kill_file.write_text(f"killed via {source} at {datetime.now(timezone.utc).isoformat()}\n")
    except OSError:
        pass
    main_task.cancel()
