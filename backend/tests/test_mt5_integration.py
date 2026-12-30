"""Reads from a REAL MT5 terminal with a demo account. Places no orders.

Normally skipped. To run it, open MT5, log in to a demo account, switch on "Algo Trading",
and in PowerShell, from the backend folder:
    $env:MT5_INTEGRATION = "1"; pytest -m mt5 -v -s; Remove-Item Env:MT5_INTEGRATION
With several terminals installed, also set MT5_TERMINAL_PATH to the right terminal64.exe.
"""

import os
import sys

import pytest
import pytest_asyncio

from app.connectors.mt5 import MT5Connector
from tests.test_connectors import ReadOnlyContract

pytestmark = [
    pytest.mark.mt5,
    pytest.mark.skipif(
        sys.platform != "win32" or os.environ.get("MT5_INTEGRATION") != "1",
        reason="needs Windows, an open MT5 demo terminal and MT5_INTEGRATION=1",
    ),
]


@pytest_asyncio.fixture
async def broker():
    connector = MT5Connector(terminal_path=os.environ.get("MT5_TERMINAL_PATH") or None)
    await connector.connect()
    try:
        if not (await connector.get_account_info()).is_demo:
            pytest.exit("STOPPED: the open MT5 terminal is not on a demo account", returncode=1)
        yield connector
    finally:
        await connector.disconnect()


@pytest.mark.asyncio
async def test_show_what_mt5_says(broker):
    """Compare this with what you see in the terminal (-s makes it visible)."""
    account = await broker.get_account_info()
    print(f"\n{account}")
    print(await broker.get_symbol_spec("EURUSD"))
    print(await broker.get_price("EURUSD"))
    print(f"open positions: {len(await broker.get_positions())}")
    assert account.is_demo


class TestMT5ReadOnlyContract(ReadOnlyContract):
    @pytest.fixture
    def broker(self, broker):
        return broker
