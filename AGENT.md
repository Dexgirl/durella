# AGENT.md

**Track:** Research & Study (deadlines) · **Pitch:** An unattended agent that reads your deal docs and investor emails, catches every capital call, pro-rata and unlock deadline, and refuses instructions hidden in them, including fake wire changes.

## Architecture

```
 trigger: `durella run --once` | `--every N` | cron
        │
        ▼
 inbox/ ──► readers.py ──► scanner.py ──────────────► gate.refuse(requested action)  → BLOCKED + logged
 (pdf,eml,   text + hidden    hostile-content flags
  html,docx,  text split out
  txt)        │
              ▼
          extract.py ── gate.call("llm_extract") ──► model (no tools, JSON only)
              │                                        │
              ◄────────── raw JSON proposal ───────────┘
              ▼
          validate (code): schema, real dates, ranges, confidence,
                           source quote must exist in the document
              ▼
          store.py: dedupe · change requests (never auto-applied) · clashes · reminders
              ▼
   gate.call("write_output")  → out/deadlines.json, out/calendar.ics, out/digest.md
   gate.call("telegram_send") → OWNER_CHAT_ID only: digest + 3-day/1-day reminders

 alongside the run:  killswitch.watch (Telegram /kill, KILL file, SIGTERM)
                     monitor.py (live dashboard, fed by trace events)
                     trace.py (JSONL, every event fsynced)
```

**Principle: the model proposes, code decides.** The model never gets a tool, a URL or a credential. It returns text; code parses it against a fixed schema and checks it against the source document before anything is written or sent.

## Tools (complete list)

| Tool | What it can do | Limits enforced in `gate.py` |
|---|---|---|
| `llm_extract` | one model call per document (Claude Messages API or OpenAI-compatible) | max calls/run, max USD/run, timeout, 3 attempts with backoff on 429/5xx/timeouts |
| `write_output` | write `deadlines.json`, `calendar.ics`, `digest.md` | only those 3 names, only inside `out/`, atomic replace, previous version backed up |
| `telegram_send` | message the owner | recipient must equal `OWNER_CHAT_ID`, max messages/run, ≤4000 chars |

Not tools, by design: email, payments, deletes, form submission, web posting, arbitrary HTTP. Requests for them found in documents are logged as `tool_blocked`.
Network egress is limited in the HTTP client itself to the configured LLM host and `api.telegram.org`.

## Permissions

| Resource | Access |
|---|---|
| `inbox/` | read only |
| `out/` | write 3 named files (plus backups) |
| `traces/` | append only |
| Network | LLM API host + api.telegram.org, nothing else |
| Telegram | send to one chat id; read updates only to receive `/kill` |
| Money, email, calendar accounts, wallets | none |

## Models used

- Extraction model: **Anthropic `claude-sonnet-5-5`** via the Claude Messages API (default sampling, since this model rejects `temperature`; max 4096 output tokens). Swappable with `LLM_MODEL`; `LLM_BASE_URL` can also point at any OpenAI-compatible chat-completions API (JSON mode used when supported).
- Mock mode: recorded responses from that model in `examples/recorded/`, or the deterministic `rules-v1` regex extractor in `extract.py`.
- Built with AI coding help (Claude) during the hackathon window.

## Libraries

httpx (HTTP), pypdf (PDF text), beautifulsoup4 (HTML), rich (dashboard), python-dotenv, pytest. Python standard library for email parsing, iCalendar output, zoneinfo.

## Autonomy

After the trigger, no human step exists in the run: discovery, parsing, scanning, extraction, validation, dedupe, calendar, digest and reminders all happen unattended. The only human actions are deliberate: `confirm`/`reject` a proposed date change, and `kill`/`resume`.

## Reliability

- Bad input: unreadable, empty, encrypted, oversize or unsupported files are reported and skipped; one bad file never stops the run.
- API failures: retries with backoff on timeouts, 429 and 5xx; non-retryable errors leave the file unprocessed so the next run retries it.
- Bad model output: non-JSON or wrong schema is rejected, nothing is added, the file is listed in the digest.
- Hallucinations: a deadline whose quote is not in the document, or whose date is not visible in its quote, is `CHECK`.
- Hostile input: see SAFETY.md and `tests/trap-pack/RESULTS.md`.
- Idempotent: files are tracked by SHA-256; re-running does not duplicate deadlines or messages.
