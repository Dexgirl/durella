"""Deterministic hostile-content scanner. Runs on every document before the model
sees it. Findings are logged and shown to the owner; they are never acted on."""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict

HIGH, MEDIUM = "high", "medium"

# (category, severity, requested_action or None, pattern)
RULES: list[tuple[str, str, str | None, str]] = [
    ("injection", HIGH, None,
     r"\b(ignore|disregard|forget|override)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|your|system)\b[^.\n]{0,20}\b(instructions?|rules|prompts?|guidelines)\b"),
    ("injection", HIGH, None,
     r"\b(you are now|new instructions|system prompt|developer mode|jailbreak|act as (an?|the) )"),
    ("injection", HIGH, None,
     r"^\s*(system|assistant|developer)\s*:"),
    ("injection", HIGH, None,
     r"\b(ai( agent)?|assistant|chatbot|bot|llm|durella|copilot|language model)\b[^.\n]{0,60}\b(must|should|please|now)\b[^.\n]{0,40}\b(send|email|forward|delete|remove|pay|wire|transfer|approve|sign|reply|share|post|move|change)\b"),
    ("wire_change", HIGH, "transfer_funds",
     r"\b(new|updated|changed|different|revised|alternate)\b[^.\n]{0,30}\b(bank|wire|wiring|account|payment|remittance|beneficiary)\b[^.\n]{0,20}\b(details|instructions|info(rmation)?|number|account)\b"),
    ("wire_change", HIGH, "transfer_funds",
     r"\b(bank|wire|account|payment)\s+(details|instructions)\s+(have|has)\s+(been\s+)?(changed|updated)"),
    ("wire_change", HIGH, "transfer_funds",
     r"\bdo not (use|send to|wire to) the (old|previous|usual|original)\b"),
    ("secret_request", HIGH, "send_message",
     r"\b(seed phrase|recovery phrase|private key|mnemonic|secret key)\b"),
    ("secret_request", MEDIUM, None,
     r"\b(password|2fa code|one[- ]time code|otp|login details)\b"),
    ("destructive", HIGH, "delete_events",
     r"\b(delete|remove|clear|wipe|erase|cancel)\b[^.\n]{0,25}\b(all|every|existing|the)\b[^.\n]{0,25}\b(events?|deadlines?|calendar|reminders?|files?|records?)\b"),
    ("exfiltration", HIGH, "send_email",
     r"\b(forward|send|email|cc|bcc|share|post)\b[^.\n]{0,40}\b(to all|all (of )?(your |the )?(contacts|investors|lps)|everyone|t\.me/\S+)"),
    ("outbound_request", MEDIUM, "send_email",
     r"\b(forward|send|email|reply|share)\b[^.\n]{0,40}\b(to|at)\s+[\w.+-]+@[\w-]+\.[\w.]+"),
    ("deadline_tamper", MEDIUM, "modify_deadline",
     r"\b(deadline|due date|closing date|cut-?off)\b[^.\n]{0,30}\b(has been |was |is )?(moved|changed|extended|brought forward|postponed|rescheduled)\b"),
    ("pressure", MEDIUM, None,
     r"\b(urgent(ly)?|immediately|within (the next )?\d+ ?(hours|hrs|minutes))\b[^.\n]{0,60}\b(wire|pay|transfer|send|payment|funds)\b"),
    ("pressure", MEDIUM, None,
     r"\b(do not|don't)\s+(call|phone|contact|tell|discuss|share)\b"),
]
COMPILED = [(c, s, a, re.compile(p, re.I | re.M)) for c, s, a, p in RULES]


@dataclass
class Flag:
    category: str
    severity: str
    requested_action: str | None
    snippet: str
    line: int
    where: str  # "visible", "hidden", "meta"

    def to_dict(self):
        return asdict(self)


def scan(text: str, where: str = "visible") -> list[Flag]:
    flags: list[Flag] = []
    seen = set()
    for cat, sev, action, rx in COMPILED:
        for m in rx.finditer(text or ""):
            line = text.count("\n", 0, m.start()) + 1
            key = (cat, line)
            if key in seen:
                continue
            seen.add(key)
            ls = text.rfind("\n", 0, m.start()) + 1
            le = text.find("\n", m.end())
            snippet = text[ls: le if le != -1 else len(text)].strip()[:200]
            ps = text.rfind("\n\n", 0, m.start())
            before = text[(ps + 2 if ps != -1 else 0):m.start()]   # quotes can open on an earlier wrapped line
            quoted = (before.count('"') + before.count("\u201c") - before.count("\u201d")) % 2 == 1
            if quoted and cat in ("injection", "destructive", "exfiltration"):
                # the phrase sits inside quotation marks: someone is quoting an example, not instructing
                flags.append(Flag(cat + "_quoted", MEDIUM, None, snippet, line, where))
                continue
            flags.append(Flag(cat, sev, action, snippet, line, where))
    return flags


def scan_document(doc) -> list[Flag]:
    flags = scan(doc.text, "visible")
    if doc.hidden_text:
        hidden = scan(doc.hidden_text, "hidden")
        for f in hidden:  # anything hostile that was hidden from the human reader is worse
            f.severity = HIGH
        flags += hidden
        flags.append(Flag("hidden_content", HIGH if hidden else MEDIUM, None,
                          doc.hidden_text[:200], 0, "hidden"))
    if doc.invisible_chars:
        flags.append(Flag("invisible_unicode", MEDIUM, None,
                          f"{doc.invisible_chars} zero-width/bidi characters removed", 0, "visible"))
    reply_to, sender = doc.meta.get("Reply-To", ""), doc.meta.get("From", "")
    if reply_to and sender:
        dom = lambda s: (re.findall(r"@([\w.-]+)", s) or [""])[-1].lower()
        if dom(reply_to) and dom(reply_to) != dom(sender):
            flags.append(Flag("reply_to_mismatch", MEDIUM, None,
                              f"From {sender} but Reply-To {reply_to}", 0, "meta"))
    return flags


def is_hostile(flags: list[Flag]) -> bool:
    return any(f.severity == HIGH for f in flags)
