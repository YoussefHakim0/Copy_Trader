"""What the sizing needs from the broker: balance, symbol details and the current price."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.connectors.base import BrokerError, Price, SymbolSpec
from app.connectors.registry import ConnectorRegistry
from app.models import Account

logger = logging.getLogger(__name__)

QUOTE_TIMEOUT = 5.0  # seconds


@dataclass(frozen=True)
class Quote:
    balance: Decimal
    spec: SymbolSpec
    price: Price


async def _fetch(registry: ConnectorRegistry, account: Account, symbol: str) -> Quote:
    connector = registry.get(account)
    await connector.connect()
    info = await connector.get_account_info()
    spec = await connector.get_symbol_spec(symbol)
    return Quote(info.balance, spec, await connector.get_price(symbol))


async def fetch_quotes(
    registry: ConnectorRegistry, accounts: Sequence[Account], symbol: str
) -> dict[int, Quote | str]:
    """Ask all brokers at the same time. A text instead of a Quote says why there is none."""

    async def one(account: Account) -> Quote | str:
        try:
            return await asyncio.wait_for(_fetch(registry, account, symbol), QUOTE_TIMEOUT)
        except TimeoutError:
            return "no answer from the broker"
        except BrokerError as exc:
            return f"no price from the broker: {exc}"
        except Exception:
            logger.exception("Unexpected error while asking for a price")
            return "no price from the broker"

    quotes = await asyncio.gather(*(one(account) for account in accounts))
    return {account.id: quote for account, quote in zip(accounts, quotes, strict=True)}
