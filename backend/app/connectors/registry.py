"""Which connector belongs to which account. Only simulated brokers for now."""

from __future__ import annotations

from functools import lru_cache
from typing import Protocol

from app.connectors.base import BrokerConnector, BrokerError
from app.connectors.simulated import SimulatedConnector
from app.core.config import get_settings
from app.models import Account


class ConnectorRegistry(Protocol):
    def get(self, account: Account) -> BrokerConnector: ...


class SimulatedRegistry:
    """One pretend broker per account, starting with the account's size as balance.

    It lives in the memory of one process: the API and the workers each have their own.
    """

    def __init__(self) -> None:
        self._connectors: dict[int, SimulatedConnector] = {}

    def get(self, account: Account) -> SimulatedConnector:
        if account.id not in self._connectors:
            self._connectors[account.id] = SimulatedConnector(balance=account.size_usd)
        return self._connectors[account.id]


@lru_cache
def get_registry() -> ConnectorRegistry:
    if get_settings().app_env == "prod":
        # Pretend trades must never look like real ones
        raise BrokerError("there is no real broker connector yet")
    return SimulatedRegistry()
