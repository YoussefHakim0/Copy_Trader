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
from urllib.parse import unquote, urlsplit

from app.core.config import Settings, get_settings

MASK = "***"
MIN_LITERAL_LEN = 6  # shorter values would mask normal words

MAX_LOG_CHARS = 20_000  # one log entry, including its traceback

# Speed matters here: outsiders control part of the logs (e.g. the address they request).
# Every pattern below reads a piece of text once and never goes back over it. "++" and "*+"
# mean "don't go back", and (?<!...) allows a match to start only at the start of a word.
_SENSITIVE_WORDS = (
    r"password|passwd|passphrase|secret|token|api[_-]?key|private[_-]?key|master[_-]?key"
    r"|authorization|credential|cookie|totp|otp[_-]code|session[_-]id|copier_session"
)
_SENSITIVE_KEY = rf"(?<![\w-])(?=[\w-]*?(?:{_SENSITIVE_WORDS})|(?:pwd|otp)(?![\w-]))[\w-]++"

_KEY_VALUE = re.compile(
    rf"(?P<key>{_SENSITIVE_KEY}[\"']?\s*+[:=]\s*+)"
    r"(?:"
    # a value in quotes: everything up to the closing quote
    r"(?P<open>b?(?P<q>[\"']))(?:\\.|(?!(?P=q))[^\\\n])*+(?P<close>(?P=q)?)"
    # no quotes: also the words after it, up to a separator or the next "name="
    r"|[^\"'\s,&;}]++(?:[ \t]++(?![\w-]++[\"']?\s*+[:=])[^\"'\s,&;}]++)*+"
    r")",
    re.IGNORECASE,
)

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Bearer / Basic auth values: "Bearer abc.def" -> "Bearer ***"
    (re.compile(r"(?i)\b(bearer|basic)\s++[A-Za-z0-9\-._~+/]++=*+"), r"\1 " + MASK),
    # JSON Web Tokens
    (
        re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_-]++\.[A-Za-z0-9_-]++\.[A-Za-z0-9_-]++"),
        MASK,
    ),
    # Passwords in URLs: scheme://user:password@host -> scheme://user:***@host
    (re.compile(r"(?P<pre>://[^:/@\s]*+:)[^@\s]{1,256}+@"), r"\g<pre>" + MASK + "@"),
]


def _mask_value(match: re.Match[str]) -> str:
    return f"{match['key']}{match['open'] or ''}{MASK}{match['close'] or ''}"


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
        return _KEY_VALUE.sub(_mask_value, text)


class RedactingFormatter(logging.Formatter):
    """Formats the record (message, args and traceback), then redacts the result."""

    def __init__(self, fmt: str, redactor: Redactor) -> None:
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        text = self._redactor.redact(super().format(record))
        # Shorten after masking: half a secret would no longer be recognised
        return text if len(text) <= MAX_LOG_CHARS else text[:MAX_LOG_CHARS] + "...[truncated]"


# One shared redactor for the whole app
redactor = Redactor()


def register_secret(value: str | None) -> None:
    """Call this for any secret value that enters memory (e.g. after decrypting)."""
    redactor.add_secret(value)


def secrets_from_settings(settings: Settings) -> Iterator[str | None]:
    yield settings.master_key.get_secret_value()
    yield settings.session_secret.get_secret_value()
    for url in (settings.database_url, settings.redis_url):
        password = urlsplit(url.get_secret_value()).password
        yield password
        yield unquote(password) if password else None  # "p%40ss" in the URL means "p@ss"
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


_SENSITIVE_KEY_RE = re.compile(_SENSITIVE_KEY, re.IGNORECASE)


def is_sensitive_key(name: str) -> bool:
    """True for key names like 'password', 'api_key', 'ctrader_token'."""
    return bool(_SENSITIVE_KEY_RE.fullmatch(name))
