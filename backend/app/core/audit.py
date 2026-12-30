"""Audit log service: the only way the app writes to audit_log.

Usage, inside the same transaction as the action itself:
    record(session, actor="user:1", action="account.enable", target="account:3", ip=ip)
    session.commit()

For events that must be saved even if the main transaction fails
(e.g. a denied login), use record_independent().
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging_setup import MASK, is_sensitive_key, redactor
from app.models import AuditLog, AuditResult

NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(?:[.:][a-z0-9_\-]+)*$")  # "auth.login", "user:1"
MAX_NAME_LEN = 64
MAX_TARGET_LEN = 128
MAX_DETAIL_KEYS = 50
MAX_LIST_ITEMS = 50
MAX_STRING_LEN = 500
MAX_DEPTH = 3


def _check_name(value: str, field: str) -> str:
    if not value or len(value) > MAX_NAME_LEN or not NAME_RE.match(value):
        raise ValueError(f"invalid audit {field}: use lowercase like 'auth.login' or 'user:1'")
    return value


def _check_ip(ip: str | None) -> str | None:
    if ip is None:
        return None
    return str(ipaddress.ip_address(ip))  # raises ValueError if not a real IP


def _clean_value(value: Any, depth: int) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Mapping | list | tuple) and depth >= MAX_DEPTH:
        return "[nested too deep]"
    if isinstance(value, Mapping):
        return _clean_mapping(value, depth + 1)
    if isinstance(value, list | tuple):
        return [_clean_value(v, depth + 1) for v in list(value)[:MAX_LIST_ITEMS]]
    text = redactor.redact(str(value))  # Decimal, datetime etc. become safe strings
    if len(text) > MAX_STRING_LEN:
        return text[:MAX_STRING_LEN] + "...[truncated]"
    return text


def _clean_mapping(data: Mapping[str, Any], depth: int = 0) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for i, (key, value) in enumerate(data.items()):
        if i >= MAX_DETAIL_KEYS:
            cleaned["_truncated"] = True
            break
        name = str(key)[:MAX_NAME_LEN]
        cleaned[name] = MASK if is_sensitive_key(name) else _clean_value(value, depth)
    return cleaned


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    result: AuditResult = AuditResult.OK,
    target: str | None = None,
    ip: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> AuditLog:
    """Add an audit entry to the session. The caller commits it with the action."""
    entry = AuditLog(
        actor=_check_name(actor, "actor"),
        action=_check_name(action, "action"),
        target=redactor.redact(target)[:MAX_TARGET_LEN] if target else None,
        ip=_check_ip(ip),
        result=result,
        details=_clean_mapping(details or {}),
    )
    session.add(entry)
    return entry


def record_independent(session_factory: Callable[[], Session], **kwargs: Any) -> None:
    """Write and commit an audit entry in its own transaction.

    Use for events that must be kept even when the main work is rolled back.
    """
    with session_factory() as session:
        record(session, **kwargs)
        session.commit()