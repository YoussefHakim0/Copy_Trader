"""Read-only check that Python can talk to the open MT5 terminal. Places no orders."""

import MetaTrader5 as mt5

if not mt5.initialize():
    print("Could not connect to MT5:", mt5.last_error())
    raise SystemExit(1)

terminal = mt5.terminal_info()
account = mt5.account_info()
print("Terminal connected to server:", terminal.connected)
print("Algo trading allowed in terminal:", terminal.trade_allowed)
print("Account:", account.login, "on", account.server)
print("Balance:", account.balance, account.currency)
print("Trading allowed on account:", account.trade_allowed)

eurusd = mt5.symbol_info("EURUSD")
if eurusd:
    print("EURUSD volume min/step/max:", eurusd.volume_min, eurusd.volume_step, eurusd.volume_max)

mt5.shutdown()