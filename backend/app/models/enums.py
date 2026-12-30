from enum import StrEnum


class Platform(StrEnum):
    MT5 = "mt5"
    CTRADER = "ctrader"


class Program(StrEnum):
    HIGH_STAKES = "high_stakes"
    HYPER_GROWTH = "hyper_growth"
    PRO_GROWTH = "pro_growth"
    BOOTCAMP = "bootcamp"
    OTHER = "other"


class SizingMode(StrEnum):
    RISK_PERCENT = "risk_percent"
    MULTIPLIER = "multiplier"
    FIXED = "fixed"


class AccountStatus(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    PAUSED = "paused"
    ERROR = "error"


class SecretKind(StrEnum):
    # These are labels for the kind of secret, not secrets themselves
    CTRADER_ACCESS_TOKEN = "ctrader_access_token"  # noqa: S105
    CTRADER_REFRESH_TOKEN = "ctrader_refresh_token"  # noqa: S105
    MT5_PASSWORD = "mt5_password"  # noqa: S105


class AuditResult(StrEnum):
    OK = "ok"
    DENIED = "denied"
    ERROR = "error"


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"  # the only one for now


class MasterOrderStatus(StrEnum):
    PENDING = "pending"  # saved, nothing sent yet
    DISPATCHING = "dispatching"  # being copied to the accounts
    COMPLETED = "completed"
    PARTIALLY_FAILED = "partially_failed"  # some accounts have the trade, some don't
    FAILED = "failed"
    CANCELLED = "cancelled"


class ChildOrderStatus(StrEnum):
    PENDING = "pending"
    BLOCKED = "blocked"  # refused by our own rules, never sent
    QUEUED = "queued"  # allowed, waiting to be sent
    SENT = "sent"  # on its way: the broker's answer is not known yet
    UNKNOWN = "unknown"  # maybe at the broker: ask it before doing anything else
    FILLED = "filled"
    REJECTED = "rejected"  # refused by the broker
    FAILED = "failed"  # a technical problem
    CLOSED = "closed"  # the position was closed again


class ActionKind(StrEnum):
    MODIFY_SL_TP = "modify_sl_tp"
    PARTIAL_CLOSE = "partial_close"
    CLOSE = "close"


class MasterActionStatus(StrEnum):
    PENDING = "pending"
    DISPATCHING = "dispatching"
    COMPLETED = "completed"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"  # changed nothing on any account


class ChildActionStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    SENT = "sent"  # on its way: the broker's answer is not known yet
    DONE = "done"
    SKIPPED = "skipped"  # nothing to do on this account
    FAILED = "failed"
    UNKNOWN = "unknown"  # maybe carried out: look at the position before doing anything else
