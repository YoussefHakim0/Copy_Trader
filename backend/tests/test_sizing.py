"""Position sizes, with examples you can check by hand."""

import random
from dataclasses import replace
from decimal import Decimal

import pytest

from app.connectors.base import OrderRequest, Side
from app.connectors.simulated import DEFAULT_SYMBOLS, SimulatedConnector
from app.copier.sizing import MasterOrder, SizingAccount, preview_sizes, size_order
from app.models import SizingMode

D = Decimal
SPECS = {spec.symbol: spec for spec in DEFAULT_SYMBOLS}
EURUSD = SPECS["EURUSD"]  # tick 0.00001 = 1.00 per lot, volume 0.01 to 100, step 0.01
XAUUSD = SPECS["XAUUSD"]  # tick 0.01 = 1.00 per lot, volume 0.01 to 50, step 0.01
RISK, MULTIPLIER, FIXED = SizingMode.RISK_PERCENT, SizingMode.MULTIPLIER, SizingMode.FIXED


def size(mode=RISK, value="1", balance="100000", spec=EURUSD, entry="1.08500", sl="1.08300", **kw):
    """Default: 1% of 100,000 on EURUSD with a stop loss 20 pips away."""
    kw = {name: D(v) for name, v in kw.items()}
    return size_order(mode, D(value), D(balance), spec, D(entry), D(sl), **kw)


# --- risk percent ---


def test_eurusd_example():
    # Risk: 100,000 x 1% = 1,000. Loss per lot: 20 pips = 200 ticks x 1.00 = 200.
    # 1,000 / 200 = 5 lots
    result = size()
    assert (result.volume, result.risk_amount) == (D("5.00"), D("1000"))
    assert (result.skipped, result.reason) == (False, "")


def test_xauusd_example():
    # Risk: 50,000 x 1% = 500. Loss per lot: 5.00 = 500 ticks x 1.00 = 500.
    # 500 / 500 = 1 lot
    result = size(balance="50000", spec=XAUUSD, entry="2400.00", sl="2395.00")
    assert (result.volume, result.risk_amount) == (D("1.00"), D("500"))


def test_sell_gives_the_same_size_as_buy():
    assert size(sl="1.08700") == size(sl="1.08300")


def test_rounds_down_never_up():
    # Risk: 123,700 x 1% = 1,237. Loss per lot: 100 pips = 1,000.
    # 1,237 / 1,000 = 1.237 lots -> 1.23, which risks 1,230
    result = size(balance="123700", sl="1.07500")
    assert (result.volume, result.risk_amount) == (D("1.23"), D("1230"))
    # 1.2399 would be 1.24 with normal rounding
    assert size(balance="123990", sl="1.07500").volume == D("1.23")


def test_almost_a_full_step_is_still_rounded_down():
    # 0.00...01 below what 5 lots need: more digits than Decimal can calculate with
    balance = D("99999." + "9" * 40)
    result = size_order(RISK, D("1"), balance, EURUSD, D("1.08500"), D("1.08300"))
    assert result.volume == D("4.99")


# --- limits ---


def test_too_small_is_skipped():
    # Risk: 100 x 1% = 1. Loss per lot: 200. 1 / 200 = 0.005 lots, minimum is 0.01
    result = size(balance="100")
    assert result.skipped
    assert (result.volume, result.risk_amount) == (D("0"), D("0"))
    assert result.reason == "below minimum volume of 0.01"


def test_exactly_the_minimum_is_traded():
    result = size(balance="200")  # 2 / 200 = 0.01
    assert (result.volume, result.skipped) == (D("0.01"), False)


def test_capped_at_the_symbol_maximum():
    result = size(balance="10000000")  # 100,000 / 200 = 500 lots, maximum is 100
    assert (result.volume, result.risk_amount) == (D("100"), D("20000"))
    assert not result.skipped
    assert result.reason == "capped at the symbol's maximum volume of 100"


def test_capped_at_the_account_max_lot():
    result = size(max_lot="2")  # 5 lots wanted
    assert (result.volume, result.risk_amount) == (D("2"), D("400"))
    assert result.reason == "capped at the account's max lot of 2"


def test_max_lot_above_the_wanted_volume_changes_nothing():
    assert size(max_lot="10") == size()


def test_max_lot_between_two_steps_is_rounded_down():
    assert size(max_lot="2.019").volume == D("2.01")


def test_max_lot_below_the_minimum_is_skipped():
    result = size(max_lot="0.005")
    assert result.skipped
    assert "below minimum volume" in result.reason
    assert "max lot" in result.reason


@pytest.mark.parametrize("mode", list(SizingMode))
@pytest.mark.parametrize("balance", ["0", "-50"])
def test_account_without_balance_is_skipped(mode, balance):
    result = size(mode, balance=balance, master_volume="1")
    assert (result.skipped, result.reason) == (True, "no balance")


# --- multiplier and fixed ---


def test_multiplier():
    # 2 lots x 0.5 = 1 lot. Risk: 1 x 200 = 200
    result = size(MULTIPLIER, "0.5", master_volume="2")
    assert (result.volume, result.risk_amount) == (D("1.0"), D("200"))


def test_multiplier_rounds_down():
    assert size(MULTIPLIER, "0.33", master_volume="0.55").volume == D("0.18")  # 0.1815


def test_multiplier_needs_a_master_volume():
    with pytest.raises(ValueError, match="master_volume"):
        size(MULTIPLIER, "0.5")


def test_fixed():
    result = size(FIXED, "0.75")  # 0.75 x 200 = 150
    assert (result.volume, result.risk_amount) == (D("0.75"), D("150"))


def test_fixed_follows_the_limits_too():
    assert size(FIXED, "0.759").volume == D("0.75")
    assert size(FIXED, "0.001").skipped
    assert size(FIXED, "500").volume == D("100")


# --- impossible input ---


def test_zero_stop_loss_distance_is_an_error():
    with pytest.raises(ValueError, match="distance is zero"):
        size(sl="1.08500")


@pytest.mark.parametrize(
    "bad",
    [
        {"sl": "0"},
        {"sl": "-1"},
        {"entry": "-1"},
        {"value": "0"},
        {"value": "-1"},
        {"value": "101"},
        {"max_lot": "0"},
        {"master_volume": "-1"},
        {"balance": "NaN"},
    ],
)
def test_impossible_values_are_errors(bad):
    with pytest.raises(ValueError):
        size(**bad)


@pytest.mark.parametrize(
    "name",
    ["value", "account_balance", "entry_price", "sl_price", "master_volume", "max_lot"],
)
def test_floats_are_refused(name):
    values = {
        "value": D("1"),
        "account_balance": D("100000"),
        "entry_price": D("1.085"),
        "sl_price": D("1.083"),
        "master_volume": D("1"),
        "max_lot": D("10"),
    }
    values[name] = float(values[name])
    with pytest.raises(TypeError, match=f"{name} must be a Decimal, not float"):
        size_order(RISK, spec=EURUSD, **values)


def test_unknown_mode_is_an_error():
    with pytest.raises(ValueError):
        size("double_or_nothing")


# --- the most important rule, with many random numbers ---


def test_risk_is_never_above_the_requested_risk():
    rng = random.Random(24)  # noqa: S311 - always the same numbers, so a failure can be repeated
    traded = 0
    for _ in range(5000):
        spec = rng.choice(DEFAULT_SYMBOLS)
        balance = D(rng.randint(10_000, 50_000_000)) / 100
        percent = D(rng.randint(1, 500)) / 100
        entry = spec.tick_size * rng.randint(100_000, 5_000_000)
        distance = spec.tick_size * rng.randint(1, 50_000)
        sl = entry - distance if rng.random() < 0.5 else entry + distance
        result = size_order(RISK, percent, balance, spec, entry, sl)

        requested = balance * percent / 100
        assert result.risk_amount <= requested
        if result.skipped:
            continue
        traded += 1
        assert spec.volume_min <= result.volume <= spec.volume_max
        assert result.volume % spec.volume_step == 0
        if not result.reason:  # not capped: one step more would be too much
            loss_per_lot = distance / spec.tick_size * spec.tick_value
            assert (result.volume + spec.volume_step) * loss_per_lot > requested
    assert traded > 1000  # the loop really tested something


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("symbol", "entry", "sl"),
    [
        ("EURUSD", "1.08500", "1.08137"),
        ("XAUUSD", "2400.00", "2411.37"),
        ("US30", "40000.00", "39871.50"),
    ],
)
async def test_simulated_broker_loses_exactly_the_risk_amount(symbol, entry, sl):
    entry, sl = D(entry), D(sl)
    result = size_order(RISK, D("1"), D("100000"), SPECS[symbol], entry, sl)
    broker = SimulatedConnector(balance=D("100000"))
    await broker.connect()
    broker.set_price(symbol, entry, entry)
    side = Side.BUY if sl < entry else Side.SELL
    await broker.place_order(
        OrderRequest(client_order_id="x", symbol=symbol, side=side, volume=result.volume, sl=sl)
    )
    broker.set_price(symbol, sl, sl)
    lost = D("100000") - (await broker.get_account_info()).balance
    assert lost == result.risk_amount
    assert D("0") < lost <= D("1000")


# --- the preview ---

ORDER = MasterOrder(
    spec=EURUSD, side=Side.BUY, entry_price=D("1.08500"), sl_price=D("1.08300"), volume=D("2")
)


def test_preview_sizes_every_account():
    accounts = [
        SizingAccount(label="100K", balance=D("100000"), mode=RISK, value=D("1")),
        SizingAccount(
            label="capped", balance=D("100000"), mode=RISK, value=D("1"), max_lot=D("3")
        ),
        SizingAccount(label="half", balance=D("50000"), mode=MULTIPLIER, value=D("0.5")),
        SizingAccount(label="fixed", balance=D("20000"), mode=FIXED, value=D("0.10")),
        SizingAccount(label="empty", balance=D("0"), mode=RISK, value=D("1")),
    ]
    preview = preview_sizes(ORDER, accounts)
    assert [account for account, _ in preview] == accounts
    assert [r.volume for _, r in preview] == [D("5"), D("3"), D("1"), D("0.10"), D("0")]
    assert [r.risk_amount for _, r in preview] == [D(1000), D(600), D(200), D(20), D(0)]
    assert [r.skipped for _, r in preview] == [False, False, False, False, True]


def test_preview_without_accounts():
    assert preview_sizes(ORDER, []) == []


@pytest.mark.parametrize(
    "wrong",
    [{"sl_price": D("1.08700")}, {"side": Side.SELL}, {"sl_price": D("1.08500")}],
)
def test_preview_refuses_a_wrong_stop_loss(wrong):
    account = SizingAccount(label="a", balance=D("100000"), mode=RISK, value=D("1"))
    with pytest.raises(ValueError, match="stop loss"):
        preview_sizes(replace(ORDER, **wrong), [account])
