"""Audit trail: one JSONL file per run. Every line is flushed and fsynced, so a
killed or crashed run still leaves a complete record up to the moment it stopped."""
from __future__ import annotations

import json
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


SECRET_KEYS = ("token", "api_key", "apikey", "authorization", "password", "secret", "bot_token")


def _is_secret(k: str) -> bool:
    k = k.lower()
    return k in SECRET_KEYS or k.endswith(("_token", "_api_key", "_secret", "_password"))


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("***" if _is_secret(k) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


class Trace:
    def __init__(self, folder: Path, run_id: str | None = None, label: str = "run"):
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.run_id = run_id or f"{stamp}-{secrets.token_hex(3)}"
        self.path = folder / f"{label}-{self.run_id}.jsonl"
        self._fh = open(self.path, "a", encoding="utf-8")
        self._seq = 0
        self._t0 = time.monotonic()
        self.observers: list[Callable[[dict], None]] = []

    def event(self, kind: str, **data) -> dict:
        self._seq += 1
        rec = {"seq": self._seq, "ts": utcnow(), "t": round(time.monotonic() - self._t0, 3),
               "run_id": self.run_id, "kind": kind, **redact(data)}
        self._fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()
        try:
            os.fsync(self._fh.fileno())
        except OSError:
            pass
        for cb in list(self.observers):
            try:
                cb(rec)
            except Exception:
                pass
        return rec

    def close(self):
        try:
            self._fh.close()
        except Exception:
            pass


def read_trace(path: str | Path) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    out.append({"kind": "corrupt_line", "raw": line[:200]})
    return out
