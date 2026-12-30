"""The last lock before real money."""

from app.connectors.base import AccountInfo, BrokerError
from app.core.config import get_settings


class LiveTradingNotAllowed(BrokerError):  # noqa: N818
    """This account isn't a demo, and ALLOW_LIVE_TRADING is off."""


def ensure_trading_allowed(account_info: AccountInfo) -> None:
    """Call this with FRESH account info before every order (step 19)."""
    # "is True": anything unclear counts as a live account
    if account_info.is_demo is True or get_settings().allow_live_trading:
        return
    raise LiveTradingNotAllowed(
        "this is not a demo account; trading on it needs ALLOW_LIVE_TRADING=true"
    )
