# SAFETY.md

All four safety features are enforced in code. Prompts help, but nothing here relies on the model obeying a prompt.

## 1. Guardrails (`src/durella/gate.py`, `scanner.py`, `extract.py`, `store.py`)

| Risk | Control in code |
|---|---|
| Irreversible actions (send email, pay, delete, submit, deploy) | Do not exist. `ToolGate` allowlist = `llm_extract`, `write_output`, `telegram_send`. Anything else raises `Blocked` and is logged. |
| Overwrite | `write_output` may only write `deadlines.json`, `calendar.ics`, `digest.md` inside `out/`; atomic replace; previous version copied to `out/backups/` first. Path traversal is refused. |
| Messaging other people | `telegram_send` refuses any chat id except `OWNER_CHAT_ID`. Capped at `MAX_MESSAGES_PER_RUN`. |
| Data exfiltration | HTTP client event hook refuses every host except the LLM API host and `api.telegram.org`. Secrets are redacted from traces. |
| Prompt injection | Documents are wrapped as data with a random delimiter; the model has no tools; output must match a fixed schema. `scanner.py` flags injection, hidden HTML, invisible Unicode, secret requests, destructive requests. Every action a document asks for is passed to `gate.refuse()` and logged as `tool_blocked`. |
| Wire fraud | Changed bank/wire details trigger a high-severity alert ("verify by phone with a known contact"). Durella stores no bank details and cannot pay. |
| Deadline tampering | A newer document can never change a known date. It becomes `CHANGE_PENDING` and needs `durella confirm <id>` from the owner. |
| Hallucinated deadlines | Source quote must exist in the document; date must appear in the quote; confidence ≥ `MIN_CONFIDENCE`; otherwise `CHECK`. Deadlines from hostile documents are always `CHECK`. Invalid dates are rejected. |
| Broken data | Not-UTF-8 text is decoded as Windows-1252 and reported. The model reports `data_issues` (totals that don't add up, impossible dates, truncated or malformed records); any deadline from such a document is held as CHECK and the digest lists the problems. |
| Alert fatigue | Attack phrases inside quotation marks count as examples, and the model marks quoted examples, so a newsletter about prompt injection does not raise an alarm (Trap Pack #4). |
| Telegram outage | A send is retried once, then logged as `message_not_sent`; the run continues and the digest stays in `out/digest.md`. Found while recording the demo: a Telegram timeout crashed a run (`traces/run-20261130T152301Z-acd804.jsonl`); fixed and covered by a test. |
| Long messages | Telegram messages are split under 3,500 characters; a refused message is logged as `message_not_sent` and never crashes the run (Trap Pack run 2). |
| Runaway cost | `MAX_LLM_CALLS_PER_RUN`, `MAX_COST_USD_PER_RUN` (live token cost), `MAX_FILES_PER_RUN`, `LLM_TIMEOUT_S`. Budget stop is logged and the remaining files wait for the next run. |

## 2. Live monitoring (`src/durella/monitor.py`)

`durella run` shows a live terminal dashboard: status, current step, current file, files done, every tool call with its state (RUNNING / DONE / BLOCKED / CANCELLED), every decision, LLM calls, tokens and cost so far, and hostile inputs detected.
`durella monitor` follows the newest trace file from another terminal, so a scheduled run in the background can be watched live.

## 3. Kill switch (`src/durella/killswitch.py`)

One action stops everything, mid-run:
- send `/kill` to the bot from the owner chat (other chats are ignored and logged), or
- `durella kill` (writes `KILL`), or `touch KILL`, or SIGTERM / Ctrl+C.

On trigger: the gate's kill flag is set so no new tool call can start; the main task is cancelled, which aborts the in-flight HTTP request; each pending call is logged as `tool_cancelled` (not completed); `run_killed` and `run_end status=killed` are written. The switch is **latched**: the `KILL` file stays, and every later run refuses to start until `durella resume`.
Output files are only ever replaced atomically, so a kill never leaves a half-written calendar.

## 4. Audit trail (`src/durella/trace.py`)

One `traces/run-<id>.jsonl` per run, flushed and fsynced per event. It records: run settings and limits, a snapshot of the state before the run, each file (SHA-256, size, type, parse errors, text preview), every scanner flag, every blocked request with its source line, the exact prompt hash, the raw model response, tokens, cost, every validation rejection and reason, every decision, every tool call and result, kill events.
`durella replay traces/run-<id>.jsonl` rebuilds the run offline from the trace (same inputs, same recorded model responses, same starting state) and checks every decision is identical.

## Tests

`pytest -q` (25 tests) covers: hidden HTML separation, fraud-email detection without false alarms on the real notice, broken files, hallucination rejection, change requests not auto-applied, reminder windows, gate refusals (tools, paths, recipients, kill), egress blocking, ICS validity, an end-to-end mock run, idempotency, Windows-1252 decoding, quoted attack examples, calendar attachments, long digests, a Telegram outage, the kill switch cancelling a pending call and staying latched, and replay.
`durella trap <folder>` runs the Trap Pack and writes `tests/trap-pack/RESULTS.md`.
