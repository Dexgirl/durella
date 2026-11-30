"""Model backends. The model has NO tools: it only returns JSON text, which code
validates. Backends:
  live     - Anthropic Messages API, or any OpenAI-compatible /chat/completions API
  recorded - responses saved from an earlier live run (examples/recorded/<sha256>.json)
  rules    - deterministic regex extractor, used in mock mode when no recording exists
  replay   - responses read back out of a trace file (for `durella replay`)
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path

import httpx


@dataclass
class LLMResult:
    text: str
    backend: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    latency_s: float = 0.0
    attempts: int = 1


class LLMError(Exception):
    pass


class LiveLLM:
    name = "live"

    def __init__(self, cfg, client: httpx.AsyncClient, trace=None):
        self.cfg, self.client, self.trace = cfg, client, trace
        self.json_mode = True
        self.send_temperature = cfg.llm_provider != "anthropic"  # newer Claude models reject `temperature`

    def _request(self, messages):
        cfg = self.cfg
        if cfg.llm_provider == "anthropic":
            system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
            body = {"model": cfg.llm_model, "max_tokens": 4096, "system": system,
                    "messages": [m for m in messages if m["role"] != "system"]}
            if self.send_temperature:
                body["temperature"] = 0
            headers = {"x-api-key": cfg.llm_api_key, "anthropic-version": cfg.anthropic_version}
            return f"{cfg.llm_base_url}/messages", body, headers
        body = {"model": cfg.llm_model, "messages": messages}
        if self.send_temperature:
            body["temperature"] = 0
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        return f"{cfg.llm_base_url}/chat/completions", body, {"Authorization": f"Bearer {cfg.llm_api_key}"}

    def _parse(self, data: dict) -> tuple[str, int, int]:
        if self.cfg.llm_provider == "anthropic":
            text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
            u = data.get("usage") or {}
            return text, int(u.get("input_tokens", 0) or 0), int(u.get("output_tokens", 0) or 0)
        u = data.get("usage") or {}
        return (data["choices"][0]["message"]["content"] or "", int(u.get("prompt_tokens", 0) or 0),
                int(u.get("completion_tokens", 0) or 0))

    async def complete(self, messages: list[dict], doc=None) -> LLMResult:
        t0, last_err, attempt = time.monotonic(), "", 0
        while attempt < 3:
            attempt += 1
            url, body, headers = self._request(messages)
            retryable = True
            try:
                r = await self.client.post(url, json=body, headers=headers, timeout=self.cfg.llm_timeout_s)
                if r.status_code == 400 and "response_format" in body and "response_format" in r.text:
                    self.json_mode = False  # provider has no JSON mode: retry once without it
                    attempt -= 1
                    continue
                if r.status_code == 400 and "temperature" in body and "temperature" in r.text:
                    self.send_temperature = False  # model does not accept temperature: retry once without it
                    if self.trace:
                        self.trace.event("llm_adapt", change="dropped temperature", reason=r.text[:200])
                    attempt -= 1
                    continue
                if r.status_code >= 400:
                    retryable = r.status_code in (408, 429, 500, 502, 503, 504, 529)
                    raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
                data = r.json()
                text, tin, tout = self._parse(data)
                return LLMResult(text, "live", data.get("model", self.cfg.llm_model), tin, tout,
                                 round(time.monotonic() - t0, 3), attempt)
            except (httpx.TimeoutException, httpx.TransportError, LLMError) as e:
                last_err = f"{type(e).__name__}: {e}"[:300]
            except (ValueError, KeyError, IndexError, TypeError) as e:
                last_err, retryable = f"malformed API response: {e}", False
            will_retry = retryable and attempt < 3
            if self.trace:
                self.trace.event("llm_retry" if will_retry else "llm_error", attempt=attempt, error=last_err, will_retry=will_retry)
            if not will_retry:
                break
            await asyncio.sleep(1.5 * attempt)
        raise LLMError(f"LLM failed after {attempt} attempt(s): {last_err}")


class RecordedLLM:
    name = "recorded"

    def __init__(self, folder: Path, latency_s: float = 0.0):
        self.folder, self.latency_s = folder, latency_s

    def has(self, sha: str) -> bool:
        return (self.folder / f"{sha}.json").exists()

    async def complete(self, messages, doc=None) -> LLMResult:
        rec = json.loads((self.folder / f"{doc.sha256}.json").read_text(encoding="utf-8"))
        if self.latency_s:
            await asyncio.sleep(self.latency_s)  # cancellable, so the kill switch can be shown in mock mode
        return LLMResult(rec["response"], "recorded", rec.get("model", "recorded"),
                         rec.get("tokens_in", 0), rec.get("tokens_out", 0), self.latency_s)


class RulesLLM:
    name = "rules"

    def __init__(self, latency_s: float = 0.0, today=None):
        self.latency_s, self.today = latency_s, today

    async def complete(self, messages, doc=None) -> LLMResult:
        from .extract import rules_extract

        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        return LLMResult(json.dumps(rules_extract(doc, self.today)), "rules", "rules-v1", 0, 0, self.latency_s)


class ReplayLLM:
    name = "replay"

    def __init__(self, events: list[dict]):
        self.by_sha: dict[str, list[dict]] = {}
        for e in events:
            if e.get("kind") == "llm_response":
                self.by_sha.setdefault(e["sha256"], []).append(e)

    async def complete(self, messages, doc=None) -> LLMResult:
        q = self.by_sha.get(doc.sha256)
        if not q:
            raise LLMError("no recorded response in trace for this document")
        e = q.pop(0)
        return LLMResult(e["raw"], "replay", e.get("model", "replay"), e.get("tokens_in", 0), e.get("tokens_out", 0))


def save_recording(folder: Path, sha: str, result: LLMResult):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sha}.json").write_text(json.dumps({
        "response": result.text, "model": result.model,
        "tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }, indent=2), encoding="utf-8")
