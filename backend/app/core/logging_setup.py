"""Logging with secret redaction.

Every log line, including exception tracebacks, passes through the Redactor
before it is written. It masks:
  1. known secret values (from settings, and broker secrets once decrypted)
  2. common secret patterns (passwords in URLs, key=value pairs, bearer tokens, JWTs)

This is a safety net, not permission to log secrets: never log them on purpose.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator
from urllib.parse import urlsplit

from app.core.config import Settings, get_settings

MASK = "***"
MIN_LITERAL_LEN = 6  # shorter values would mask normal words

_SENSITIVE_KEY = (
    r"(?:[\w-]*(?:password|passwd|secret|token|api[_-]?key|apikey|private[_-]?key"
    r"|master[_-]?key)[\w-]*|pwd|otp|totp|authorization)"
)

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Bearer / Basic auth values: "Bearer abc.def" -> "Bearer ***"
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 " + MASK),
    # JSON Web Tokens
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), MASK),
    # Passwords in URLs: scheme://user:password@host -> scheme://user:***@host
    (
        re.compile(r"(?P<pre>[a-zA-Z][a-zA-Z0-9+.\-]*://[^:/@\s]*:)[^@\s/]+@"),
        r"\g<pre>" + MASK + "@",
    ),
    # key=value, key: value, "key": "value" for sensitive key names
    (
        re.compile(
            rf"(?i)(?P<key>[\"']?\b{_SENSITIVE_KEY}\b[\"']?\s*[:=]\s*)(?P<q>[\"']?)[^\"'\s,&;}}]+"
        ),
        r"\g<key>\g<q>" + MASK,
    ),
]


class Redactor:
    """Replaces secrets in text with ***. Safe to use from several threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._literals: list[str] = []

    def add_secret(self, value: str | None) -> None:
        if not value or len(value) < MIN_LITERAL_LEN:
            return
        with self._lock:
            if value not in self._literals:
                # longest first, so a secret containing another is masked whole
                self._literals = sorted([*self._literals, value], key=len, reverse=True)

    def redact(self, text: str) -> str:
        for literal in self._literals:
            if literal in text:
                text = text.replace(literal, MASK)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text
    _SENSITIVE_KEY_RE = re.compile(rf"(?i)^(?:{_SENSITIVE_KEY})$")

    def is_sensitive_key(name: str) -> bool:
        """True for key names like 'password', 'api_key', 'ctrader_token'."""
        return bool(_SENSITIVE_KEY_RE.match(name))


class RedactingFormatter(logging.Formatter):
    """Formats the record (message, args and traceback), then redacts the result."""

    def __init__(self, fmt: str, redactor: Redactor) -> None:
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.redact(super().format(record))


# One shared redactor for the whole app
redactor = Redactor()


def register_secret(value: str | None) -> None:
    """Call this for any secret value that enters memory (e.g. after decrypting)."""
    redactor.add_secret(value)


def secrets_from_settings(settings: Settings) -> Iterator[str | None]:
    yield settings.master_key.get_secret_value()
    yield settings.session_secret.get_secret_value()
    for url in (settings.database_url, settings.redis_url):
        yield urlsplit(url.get_secret_value()).password
    if settings.telegram_bot_token:
        yield settings.telegram_bot_token.get_secret_value()


LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def setup_logging(level: str = "INFO", settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    for secret in secrets_from_settings(settings):
        register_secret(secret)

    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(LOG_FORMAT, redactor))

    root = logging.getLogger()
    root.handlers[:] = [handler]  # one handler, always redacting
    root.setLevel(level)

    # Route uvicorn's own logs (incl. request logs) through the same redacting handler
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
       
       
_SENSITIVE_KEY_RE = re.compile(rf"(?i)^(?:{_SENSITIVE_KEY})$")


def is_sensitive_key(name: str) -> bool:
    """True for key names like 'password', 'api_key', 'ctrader_token'."""
    return bool(_SENSITIVE_KEY_RE.match(name))       