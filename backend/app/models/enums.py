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