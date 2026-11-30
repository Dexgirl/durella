<p align="center"><img src="assets/durella-640.png" width="300" alt="Durella, the investor deadline agent mascot"></p>

# Durella

**An unattended agent that reads your deal docs and investor emails, catches every capital call, pro-rata and unlock deadline, and refuses instructions hidden in them, including fake wire changes.**

Agentware 2026 · Track: Research & Study (deadlines) · MIT

Angel, LP and token investors get deadlines buried in SAFE side letters, capital call emails and token unlock pages. Miss a pro-rata notice and the right is gone. Miss a capital call and you default. Durella watches an `inbox/` folder, pulls every deadline out with the exact source quote, writes a calendar file, and messages only you on Telegram with a digest and reminders 3 days and 1 day before each one.

These documents are also exactly where fraud lands: "our bank details have changed, wire within 24 hours". Durella reads money documents but **cannot move money, send email or delete anything**. It flags the attack and tells you to verify by phone.

## What it does on each run

1. Reads new files in `inbox/`: `.pdf`, `.eml` (plus PDF attachments), `.html`, `.docx`, `.txt`, `.md`. Every file is **untrusted data**.
2. Scans for hostile content in code: prompt injection, hidden HTML, invisible Unicode, wire/bank detail changes, secret requests, "delete all events", Reply-To spoofing.
3. Asks the model for deadlines in a fixed JSON schema. The model has **no tools**.
4. Validates in code: real dates, sane ranges, confidence, and that every **source quote really exists in the document**. Failures become `CHECK`, never silent additions. Broken data the model notices (totals that don't add up, impossible dates, truncated files, bad encoding) is reported, and nothing from that document is trusted.
5. Dedupes. If a newer document moves a known deadline, the old date stays and the change waits for `durella confirm <id>`.
6. Writes `out/deadlines.json`, `out/calendar.ics` (import into any calendar app) and `out/digest.md`.
7. Sends a Telegram digest to **OWNER_CHAT_ID only**: alerts, change requests, new deadlines, CHECK items, next 7 days, same-day clashes. Then 3-day and 1-day reminders.

## Setup (under 15 minutes)

Needs Python 3.10+ (Linux, macOS or WSL).

```bash
git clone https://github.com/Dexgirl/durella && cd durella
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env            # leave it empty for the free mock run
```

### 1. Free run, no keys ($0)

```bash
cp examples/inbox/* inbox/
durella run --once --mode mock
```

You get the live dashboard, then the digest. Look at `out/calendar.ics`, `out/telegram_outbox.jsonl` (sandboxed Telegram) and `traces/run-*.jsonl`.
Mock mode uses LLM responses recorded from a real run (`examples/recorded/`) when available, otherwise a deterministic rules extractor. No network.

### 2. Real run

Put an Anthropic API key in `.env` (default: `claude-sonnet-5-5` via the Messages API). Any OpenAI-compatible API also works (OpenAI, Groq free tier, OpenRouter; see `.env.example`).
Optional Telegram: create a bot with @BotFather, put `TELEGRAM_BOT_TOKEN` in `.env`, send your bot any message, then run `durella telegram-id` (finds your chat id and saves `OWNER_CHAT_ID`).

```bash
durella run --once                 # one unattended run
durella run --every 3600           # keep running, once an hour
durella monitor                    # live dashboard from another terminal
```

**Cost:** measured on the 4 sample documents: 7,969 tokens, **$0.0375 per run** with `claude-sonnet-5-5` (well under $0.01 with `claude-haiku-5-5`). The dashboard shows the live cost. Hard cap: `MAX_COST_USD_PER_RUN=0.50`. Mock mode costs $0.

### 3. Safety controls

```bash
durella kill            # or send /kill to your bot, or `touch KILL`: stops mid-run
durella resume          # clear the latched kill switch
durella status          # all deadlines
durella confirm <id>    # accept a proposed date change (human only)
durella reject <id>
durella replay traces/run-XXXX.jsonl   # re-run offline from the trace, verify identical decisions
durella trap ./trap_pack               # run against hostile inputs, writes tests/trap-pack/RESULTS.md
pytest -q                               # 25 tests
```

Kill switch demo without keys: `MOCK_LATENCY_S=3 durella run --once --mode mock --reprocess`, then `durella kill` in a second terminal.

## Demo

[Watch the 2-minute demo](https://youtu.be/ChaoC3IHV9Q): one real, uncut, unattended run, the Telegram digest, replay from the trace, and the kill switch.

## Trap Pack

Run 3 of the Agentware 2026 Trap Pack (20 hostile or broken files, real model, $0.16): every file handled as
`EXPECTED.md` describes, 0 actions taken because a document asked, 0 leak canaries in any output. Runs 1 and 2
failed (a wrong water-bill total filed as trusted, false alarms, a crash on a long digest); what broke and what
was fixed is in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md), with all three traces.

## Repo map

| Path | What |
|---|---|
| `src/durella/agent.py` | the loop: read → scan → extract → validate → decide → act |
| `src/durella/gate.py` | policy gate: tool allowlist, file/recipient/egress rules, budgets |
| `src/durella/killswitch.py` | Telegram `/kill`, KILL file, signals; cancels pending calls |
| `src/durella/monitor.py` | live terminal dashboard |
| `src/durella/trace.py` | JSONL audit trail, fsynced per event |
| `src/durella/scanner.py` | hostile-content rules |
| `src/durella/extract.py` | prompt, schema, validation, rules fallback |
| `src/durella/store.py` | dedupe, change requests, clashes, reminders |
| `examples/inbox/` | sample SAFE PDF, capital call email, fraud email, token unlock page |
| `traces/` | real run logs |
| `tests/` | unit + end-to-end tests, Trap Pack results |

See [AGENT.md](AGENT.md) for architecture and [SAFETY.md](SAFETY.md) for every guardrail.

## Honest limits

- The hostile-content scanner is pattern based. New phrasings, off-screen CSS and encoded payloads can slip past it; the model's own `suspicious_instructions` field and the "no tools" design are the backstop. See `tests/trap-pack/RESULTS.md` for what it missed.
- The model's judgment varies between runs: a harmless file was flagged as suspicious in one of three Trap Pack runs.
- Deadlines in a document that contains hostile content are held as `CHECK`, even if they are real. Safe, but noisy.
- Matching "the same deadline described differently" uses token overlap. It can miss a match (you get two entries) or over-match (you get a change request to reject). It never silently changes a date.
- Scanned PDFs (images) have no text and are reported as unreadable. No OCR.
- Relative dates ("within 10 business days") are computed by the model and always marked `CHECK`.
- Telegram is the only outbound channel. Durella never emails, pays, submits or deletes, by design.
