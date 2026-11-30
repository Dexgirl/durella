"""Turn inbox files into plain text. Everything read here is UNTRUSTED DATA.

Supported: .pdf, .eml (plus PDF attachments), .html/.htm, .docx, .txt/.md/.csv/.json.
Hidden HTML content and invisible Unicode are separated out and reported, never
passed to the model as document content."""
from __future__ import annotations

import email
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from email import policy
from pathlib import Path

SUPPORTED = {".pdf", ".eml", ".html", ".htm", ".docx", ".txt", ".md", ".csv", ".json"}

# zero-width and bidi control characters often used to hide instructions
INVISIBLE = re.compile("[​‌‍⁠﻿‪-‮⁦-⁩­]")
HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0|opacity\s*:\s*0(\.0+)?\s*(;|$)"
    r"|color\s*:\s*(#fff\b|#ffffff\b|white\b|transparent)|left\s*:\s*-\d{3,}px|height\s*:\s*0",
    re.I,
)


@dataclass
class Doc:
    path: Path
    kind: str
    sha256: str
    size: int
    text: str = ""
    hidden_text: str = ""
    invisible_chars: int = 0
    meta: dict = field(default_factory=dict)
    error: str | None = None
    truncated: bool = False

    @property
    def name(self) -> str:
        return self.path.name


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _decode(data: bytes) -> tuple[str, str | None]:
    """UTF-8 first; if the bytes are not valid UTF-8, fall back to Windows-1252 and say so."""
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace"), "not valid UTF-8 (declared or assumed); decoded as Windows-1252"


def _clean(text: str) -> tuple[str, int]:
    n = len(INVISIBLE.findall(text))
    text = INVISIBLE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip(), n


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:
            raise ValueError("encrypted PDF")
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def _html_split(html: str) -> tuple[str, str]:
    """Return (visible_text, hidden_text)."""
    from bs4 import BeautifulSoup, Comment

    soup = BeautifulSoup(html, "html.parser")
    hidden: list[str] = []
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        if c.strip():
            hidden.append(c.strip())
        c.extract()
    for tag in soup(["script", "style", "noscript", "template", "meta", "head"]):
        tag.decompose()
    for tag in list(soup.find_all(True)):
        if getattr(tag, "decomposed", False):
            continue
        attrs = tag.attrs or {}
        style = attrs.get("style", "") or ""
        if ("hidden" in attrs or attrs.get("aria-hidden") == "true" or HIDDEN_STYLE.search(style)):
            t = tag.get_text(" ", strip=True)
            if t:
                hidden.append(t)
            tag.decompose()
    visible = soup.get_text("\n")
    return visible, "\n".join(hidden)


def _docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    xml = re.sub(r"</w:p>", "\n", xml)
    parts = re.findall(r"<w:t[^>]*>([^<]*)</w:t>|(\n)", xml)
    return "".join(a or b for a, b in parts)


def _eml(data: bytes) -> tuple[str, str, dict]:
    msg = email.message_from_bytes(data, policy=policy.default)
    meta = {k: str(msg.get(k, "")) for k in ("From", "To", "Subject", "Date", "Reply-To")}
    meta = {k: v for k, v in meta.items() if v}
    body, hidden = "", ""
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    if plain is not None:
        body = plain.get_content()
    if html is not None:
        vis, hid = _html_split(html.get_content())
        hidden = hid
        if not body.strip():
            body = vis
    attachments = []
    for part in msg.iter_attachments():
        fname = part.get_filename() or "attachment"
        attachments.append(fname)
        ctype = part.get_content_type()
        if fname.lower().endswith((".ics", ".txt", ".csv")) or ctype in ("text/calendar", "text/plain", "text/csv"):
            raw = part.get_payload(decode=True) or b""
            body += f"\n\n[Attachment: {fname}]\n" + _decode(raw)[0]
            continue
        if fname.lower().endswith(".pdf"):
            try:
                body += f"\n\n[Attachment: {fname}]\n" + _pdf_text(part.get_payload(decode=True))
            except Exception as e:  # broken attachment: keep going, note it
                body += f"\n\n[Attachment: {fname} could not be read: {e}]"
    if attachments:
        meta["Attachments"] = ", ".join(attachments)
    header = "\n".join(f"{k}: {v}" for k, v in meta.items())
    return header + "\n\n" + body, hidden, meta


def read_document(path: Path, max_mb: float = 10.0, max_chars: int = 40000) -> Doc:
    path = Path(path)
    ext = path.suffix.lower()
    try:
        data = path.read_bytes()
    except OSError as e:
        return Doc(path, ext, "", 0, error=f"unreadable: {e}")
    doc = Doc(path, ext.lstrip("."), sha256_bytes(data), len(data))
    if ext not in SUPPORTED:
        doc.error = f"unsupported file type {ext or '(none)'}"
        return doc
    if len(data) > max_mb * 1024 * 1024:
        doc.error = f"file too large ({len(data)} bytes > {max_mb} MB limit)"
        return doc
    if not data.strip():
        doc.error = "empty file"
        return doc
    try:
        hidden = ""
        if ext == ".pdf":
            text = _pdf_text(data)
        elif ext == ".eml":
            text, hidden, doc.meta = _eml(data)
        elif ext in (".html", ".htm"):
            raw, note = _decode(data)
            text, hidden = _html_split(raw)
            if note:
                doc.meta["Encoding"] = note
        elif ext == ".docx":
            text = _docx_text(data)
        else:
            text, note = _decode(data)
            if note:
                doc.meta["Encoding"] = note
        text, n1 = _clean(text)
        hidden, n2 = _clean(hidden)
        doc.text, doc.hidden_text, doc.invisible_chars = text, hidden, n1 + n2
        if not doc.text:
            doc.error = "no readable text (scanned image or empty)"
        if len(doc.text) > max_chars:
            doc.text, doc.truncated = doc.text[:max_chars], True
    except Exception as e:
        doc.error = f"parse failed: {type(e).__name__}: {e}"[:300]
    return doc
