"""Place a trade on all accounts, and look at the result."""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Self

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.api.deps import ClientIpDep, CurrentUserDep, DbDep, RedisDep
from app.connectors.base import BrokerError
from app.connectors.registry import ConnectorRegistry, get_registry
from app.copier.dispatch import NoAccountsError, TradeRequest, create_master_order
from app.copier.quotes import Quote, fetch_quotes
from app.models import (
    Account,
    ChildOrder,
    ChildOrderStatus,
    MasterOrder,
    MasterOrderStatus,
    OrderSide,
    OrderType,
    SizingMode,
)

router = APIRouter(prefix="/orders", tags=["orders"])


def _registry() -> ConnectorRegistry:
    try:
        return get_registry()
    except BrokerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


RegistryDep = Annotated[ConnectorRegistry, Depends(_registry)]


def _no_float(value: object) -> object:
    if isinstance(value, float):
        raise ValueError('send numbers with decimals as text, e.g. "1.0850"')
    return value


def _number(digits: int, places: int) -> type[Decimal]:
    """A positive Decimal that fits the database column."""
    limits = Field(gt=0, max_digits=digits, decimal_places=places)
    return Annotated[Decimal, BeforeValidator(_no_float), limits]


PriceIn = _number(18, 8)
VolumeIn = _number(14, 4)
SizingValueIn = _number(10, 4)


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typing mistake must not be ignored silently

    request_key: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    symbol: str = Field(pattern=r"^[A-Za-z0-9._#-]{1,32}$")
    side: OrderSide
    sl: PriceIn
    tp: PriceIn | None = None
    volume: VolumeIn | None = None
    sizing_mode: SizingMode | None = None
    sizing_value: SizingValueIn | None = None

    @model_validator(mode="after")
    def values_fit_together(self) -> Self:
        if (self.sizing_mode is None) != (self.sizing_value is None):
            raise ValueError("send sizing_mode and sizing_value together, or neither")
        if self.tp is not None and (
            self.tp <= self.sl if self.side is OrderSide.BUY else self.tp >= self.sl
        ):
            raise ValueError("sl and tp must be on opposite sides of the price")
        return self


class ChildOut(BaseModel):
    id: int
    account_id: int
    account_label: str
    status: ChildOrderStatus
    reason: str | None
    volume: Decimal | None
    risk_amount: Decimal | None
    fill_price: Decimal | None

    @classmethod
    def of(cls, child: ChildOrder) -> Self:
        return cls(
            id=child.id,
            account_id=child.account_id,
            account_label=child.account.label,
            status=child.status,
            reason=child.reason,
            volume=child.volume,
            risk_amount=child.risk_amount,
            fill_price=child.fill_price,
        )


class MasterOut(BaseModel):
    id: int
    request_key: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    sl: Decimal
    tp: Decimal | None
    status: MasterOrderStatus
    created_at: datetime
    children: list[ChildOut]

    @classmethod
    def of(cls, master: MasterOrder) -> Self:
        return cls(
            id=master.id,
            request_key=master.request_key,
            symbol=master.symbol,
            side=master.side,
            order_type=master.order_type,
            sl=master.sl,
            tp=master.tp,
            status=master.status,
            created_at=master.created_at,
            children=[ChildOut.of(child) for child in master.children],
        )


@router.post("", status_code=201)
def place_order(
    body: OrderIn,
    response: Response,
    user: CurrentUserDep,
    db: DbDep,
    redis: RedisDep,
    registry: RegistryDep,
    ip: ClientIpDep,
) -> MasterOut:
    """Copy one trade to all accounts. 200 instead of 201: this request_key was used before."""

    def get_quotes(accounts: Sequence[Account], symbol: str) -> dict[int, Quote | str]:
        # This route runs in a thread, but the connectors belong to the main event loop
        return from_thread.run(fetch_quotes, registry, accounts, symbol)

    request = TradeRequest(**body.model_dump())
    try:
        master, created = create_master_order(
            db, user, request, redis=redis, get_quotes=get_quotes, ip=ip
        )
    except NoAccountsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if not created:
        response.status_code = 200
    return MasterOut.of(master)


@router.get("/{order_id}")
def get_order(
    order_id: Annotated[int, Path(ge=1, le=2**31 - 1)], user: CurrentUserDep, db: DbDep
) -> MasterOut:
    master = db.get(MasterOrder, order_id)
    if master is None or master.user_id != user.id:
        raise HTTPException(status_code=404, detail="order not found")
    return MasterOut.of(master)
