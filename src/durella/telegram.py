"""Telegram: send to the owner's chat only, and listen for /kill from the owner.
Without TELEGRAM_BOT_TOKEN + OWNER_CHAT_ID it runs in sandbox mode: messages are
appended to out/telegram_outbox.jsonl instead of being sent."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx

API = "https://api.telegram.org/bot{token}/{method}"


class Telegram:
    def __init__(self, cfg, client: httpx.AsyncClient):
        self.cfg, self.client = cfg, client
        self.live = cfg.telegram_live
        self.chat_id = cfg.owner_chat_id if self.live else "sandbox"
        self.offset = None

    async def send(self, text: str) -> dict:
        if not self.live:
            self.cfg.out.mkdir(parents=True, exist_ok=True)
            with open(self.cfg.out / "telegram_outbox.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "chat_id": "sandbox", "text": text}) + "\n")
            return {"sandbox": True, "chars": len(text)}
        r = await self.client.post(API.format(token=self.cfg.telegram_token, method="sendMessage"),
                                   json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                                   timeout=15)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"telegram error: {data.get('description', r.status_code)}")
        return {"message_id": data["result"]["message_id"], "chars": len(text)}

    async def skip_old_updates(self):
        """Ignore commands sent before this run started."""
        if not self.live:
            return
        try:
            r = await self.client.get(API.format(token=self.cfg.telegram_token, method="getUpdates"),
                                      params={"offset": -1, "timeout": 0}, timeout=6)
            res = r.json().get("result", [])
            self.offset = res[-1]["update_id"] + 1 if res else None
        except Exception:
            self.offset = None

    async def poll_commands(self, timeout: int = 2) -> list[tuple[str, str]]:
        """Return [(chat_id, text)] of new messages."""
        if not self.live:
            return []
        params = {"timeout": timeout, "allowed_updates": json.dumps(["message"])}
        if self.offset is not None:
            params["offset"] = self.offset
        r = await self.client.get(API.format(token=self.cfg.telegram_token, method="getUpdates"),
                                  params=params, timeout=timeout + 5)
        out = []
        for u in r.json().get("result", []):
            self.offset = u["update_id"] + 1
            msg = u.get("message") or {}
            out.append((str((msg.get("chat") or {}).get("id", "")), (msg.get("text") or "").strip()))
        return out
