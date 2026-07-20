"""Shared redaction helpers for persisted indexes and bounded excerpts."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

_WEB_ACTIVITY_RE = re.compile(r"(?ms)^##\s+웹 활동\s*$.*?(?=^##\s+|\Z)")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|"
    r"password|passwd|secret|credential)\b(\s*[:=]\s*)"
    r"([^\s,;\"']{6,}|[\"'][^\"'\n]{6,}[\"'])"
)
_EMAIL_RE = re.compile(r"(?i)(?<![\w.+-])[\w.+-]{1,64}@(?:[A-Z0-9-]+\.)+[A-Z]{2,63}(?![\w.-])")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?82[- .]?)?(?:0?1[016789]|0?2|0?[3-6][1-5])"
    r"[- .]?\d{3,4}[- .]?\d{4}(?!\d)"
)
_RRN_RE = re.compile(r"(?<!\d)\d{6}[- ]?[1-8]\d{6}(?!\d)")
_URL_RE = re.compile(r"https?://[^\s<>{}\"']+")


@dataclass(frozen=True, slots=True)
class RedactedDocument:
    """Values safe to persist in the FTS index."""

    path: str
    title: str
    content: str


def _redact_url(match: re.Match[str]) -> str:
    original = match.group(0)
    raw = original.rstrip(").,;]")
    suffix = original[len(raw) :]
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[REDACTED_URL]" + suffix
    if not parts.query and not parts.fragment:
        return raw + suffix
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return clean + "?[REDACTED]" + suffix


def redact_text(text: str, *, relative_path: str = "") -> str:
    """Redact high-risk identifiers and credentials from arbitrary text."""

    clean = text
    if relative_path.startswith("2.OUTPUT/Daily/"):
        clean = _WEB_ACTIVITY_RE.sub("", clean)
    clean = _JWT_RE.sub("[REDACTED_JWT]", clean)
    clean = _BEARER_RE.sub("Bearer [REDACTED]", clean)
    clean = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]",
        clean,
    )
    clean = _EMAIL_RE.sub("[REDACTED_EMAIL]", clean)
    clean = _PHONE_RE.sub("[REDACTED_PHONE]", clean)
    clean = _RRN_RE.sub("[REDACTED_RRN]", clean)
    return _URL_RE.sub(_redact_url, clean)


def detect_sensitive(text: str) -> dict[str, int]:
    """Count sensitive shapes without returning their values."""

    return {
        "jwt": len(_JWT_RE.findall(text)),
        "bearer": len(_BEARER_RE.findall(text)),
        "secret_assignment": len(_SECRET_ASSIGNMENT_RE.findall(text)),
        "email": len(_EMAIL_RE.findall(text)),
        "phone": len(_PHONE_RE.findall(text)),
        "rrn": len(_RRN_RE.findall(text)),
        "secret_url": sum(
            1
            for match in _URL_RE.finditer(text)
            if "?" in match.group(0) or "#" in match.group(0)
        ),
    }


def contains_sensitive(text: str) -> bool:
    """Return whether any supported sensitive shape is present."""

    return any(detect_sensitive(text).values())


def index_path(relative_path: str) -> str:
    """Return a stable FTS key that never persists a sensitive filename."""

    redacted = redact_text(relative_path)
    if redacted == relative_path:
        return relative_path
    suffix = hashlib.sha256(relative_path.encode("utf-8")).hexdigest()[:12]
    return f"{redacted}#{suffix}"


def redact_index_document(relative_path: str, title: str, content: str) -> RedactedDocument:
    """Redact path, title, and body before they enter the persistent FTS DB."""

    return RedactedDocument(
        path=index_path(relative_path),
        title=redact_text(title),
        content=redact_text(content, relative_path=relative_path),
    )
