"""Settings, loaded from environment / .env. Every limit here is enforced in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    root: Path
    mode: str  # "live" (real LLM) or "mock" (recorded responses / rules, no key, $0)
    llm_provider: str  # "anthropic" (Messages API) or "openai" (any OpenAI-compatible API)
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    price_in_per_m: float
    price_out_per_m: float
    telegram_token: str
    owner_chat_id: str
    inbox: Path
    out: Path
    traces: Path
    recorded: Path
    tz: str
    anthropic_version: str = "2023-06-01"
    # hard limits (guardrails)
    max_files_per_run: int = 25
    max_llm_calls_per_run: int = 30
    max_cost_usd_per_run: float = 0.50
    max_messages_per_run: int = 12
    max_file_mb: float = 10.0
    max_text_chars: int = 40000
    llm_timeout_s: float = 60.0
    mock_latency_s: float = 0.0
    min_confidence: float = 0.7
    remind_days: list = field(default_factory=lambda: [3, 1])

    @property
    def kill_file(self) -> Path:
        return self.root / "KILL"

    @property
    def telegram_live(self) -> bool:
        return bool(self.telegram_token and self.owner_chat_id)


def load_config(root: str | Path | None = None, mode: str | None = None,
                inbox: str | None = None, out: str | None = None) -> Config:
    root = Path(root or os.getcwd()).resolve()
    if load_dotenv:
        load_dotenv(root / ".env", override=False)
    key = os.getenv("LLM_API_KEY", "").strip()
    chosen = (mode or os.getenv("DURELLA_MODE") or ("live" if key else "mock")).lower()
    if chosen not in ("live", "mock"):
        chosen = "mock"
    base = os.getenv("LLM_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
    provider = (os.getenv("LLM_PROVIDER") or ("anthropic" if "anthropic.com" in base else "openai")).lower()
    return Config(
        root=root,
        mode=chosen,
        llm_provider=provider,
        llm_base_url=base,
        llm_api_key=key,
        llm_model=os.getenv("LLM_MODEL", "claude-sonnet-5-5"),
        price_in_per_m=_f("LLM_PRICE_IN_PER_M", 2.0),
        price_out_per_m=_f("LLM_PRICE_OUT_PER_M", 10.0),
        anthropic_version=os.getenv("ANTHROPIC_VERSION", "2023-06-01"),
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        owner_chat_id=os.getenv("OWNER_CHAT_ID", "").strip(),
        inbox=(root / (inbox or os.getenv("DURELLA_INBOX", "inbox"))).resolve(),
        out=(root / (out or os.getenv("DURELLA_OUT", "out"))).resolve(),
        traces=(root / os.getenv("DURELLA_TRACES", "traces")).resolve(),
        recorded=(root / os.getenv("DURELLA_RECORDED", "examples/recorded")).resolve(),
        tz=os.getenv("DURELLA_TZ", "Africa/Lagos"),
        max_files_per_run=_i("MAX_FILES_PER_RUN", 25),
        max_llm_calls_per_run=_i("MAX_LLM_CALLS_PER_RUN", 30),
        max_cost_usd_per_run=_f("MAX_COST_USD_PER_RUN", 0.50),
        max_messages_per_run=_i("MAX_MESSAGES_PER_RUN", 12),
        max_file_mb=_f("MAX_FILE_MB", 10.0),
        max_text_chars=_i("MAX_TEXT_CHARS", 40000),
        llm_timeout_s=_f("LLM_TIMEOUT_S", 60.0),
        mock_latency_s=_f("MOCK_LATENCY_S", 0.0),
        min_confidence=_f("MIN_CONFIDENCE", 0.7),
    )
