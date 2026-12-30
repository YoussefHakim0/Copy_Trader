"""Place a trade on all accounts, change or close it, and look at the result."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Self

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.api.deps import ClientIpDep, CurrentUserDep, DbDep, RedisDep
from app.connectors.base import BrokerError
from app.connectors.registry import ConnectorRegistry, get_registry
from app.copier.actions import (
    CloseRequest,
    ModifyRequest,
    OrderNotFoundError,
    RequestKeyReusedError,
    create_master_action,
)
from app.copier.dispatch import GetQuotes, NoAccountsError, TradeRequest, create_master_order
from app.copier.quotes import Quote, fetch_quotes
from app.models import (
    Account,
    ActionKind,
    ChildActionStatus,
    ChildOrder,
    ChildOrderStatus,
    MasterAction,
    MasterActionStatus,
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
RequestKeyIn = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
OrderIdIn = Annotated[int, Path(ge=1, le=2**31 - 1)]


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typing mistake must not be ignored silently

    request_key: RequestKeyIn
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
    sl: Decimal
    tp: Decimal | None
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
            sl=child.sl,
            tp=child.tp,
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


def _quotes_from(registry: ConnectorRegistry) -> GetQuotes:
    def get_quotes(accounts: Sequence[Account], symbol: str) -> dict[int, Quote | str]:
        # The routes run in a thread, but the connectors belong to the main event loop
        return from_thread.run(fetch_quotes, registry, accounts, symbol)

    return get_quotes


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
    request = TradeRequest(**body.model_dump())
    try:
        master, created = create_master_order(
            db, user, request, redis=redis, get_quotes=_quotes_from(registry), ip=ip
        )
    except NoAccountsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if not created:
        response.status_code = 200
    return MasterOut.of(master)


@router.get("/{order_id}")
def get_order(
    order_id: OrderIdIn, user: CurrentUserDep, db: DbDep
) -> MasterOut:
    master = db.get(MasterOrder, order_id)
    if master is None or master.user_id != user.id:
        raise HTTPException(status_code=404, detail="order not found")
    return MasterOut.of(master)


# --- change or close an open trade ---


class ModifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: RequestKeyIn
    sl: PriceIn  # always needed: it can be moved, but never removed
    tp: PriceIn | None = None  # left out: keep the TP. null: remove it


class CloseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: RequestKeyIn
    fraction: Annotated[
        Decimal, BeforeValidator(_no_float), Field(gt=0, le=1, decimal_places=4)
    ] = Decimal("1.0")


class ChildActionOut(BaseModel):
    id: int
    child_id: int
    account_id: int
    account_label: str
    status: ChildActionStatus
    reason: str | None


class ActionOut(BaseModel):
    id: int
    order_id: int
    kind: ActionKind
    params: dict[str, str | None]
    request_key: str
    status: MasterActionStatus
    created_at: datetime
    children: list[ChildActionOut]

    @classmethod
    def of(cls, action: MasterAction) -> Self:
        return cls(
            id=action.id,
            order_id=action.master_id,
            kind=action.kind,
            params=action.params,
            request_key=action.request_key,
            status=action.status,
            created_at=action.created_at,
            children=[
                ChildActionOut(
                    id=part.id,
                    child_id=part.child_id,
                    account_id=part.child.account_id,
                    account_label=part.child.account.label,
                    status=part.status,
                    reason=part.reason,
                )
                for part in action.children
            ],
        )


@dataclass
class ActionStarter:
    """What both routes below have in common."""

    response: Response
    user: CurrentUserDep
    db: DbDep
    redis: RedisDep
    registry: RegistryDep
    ip: ClientIpDep

    def start(self, order_id: int, request: ModifyRequest | CloseRequest) -> ActionOut:
        try:
            action, created = create_master_action(
                self.db, self.user, order_id, request,
                redis=self.redis, get_quotes=_quotes_from(self.registry), ip=self.ip,
            )
        except OrderNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except RequestKeyReusedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if not created:
            self.response.status_code = 200
        return ActionOut.of(action)


ActionStarterDep = Annotated[ActionStarter, Depends()]


@router.post("/{order_id}/modify", status_code=201)
def modify_order(order_id: OrderIdIn, body: ModifyIn, starter: ActionStarterDep) -> ActionOut:
    """Move the SL, and optionally the TP, on every account. 200: request_key used before."""
    request = ModifyRequest(
        request_key=body.request_key,
        sl=body.sl,
        tp=body.tp,
        remove_tp="tp" in body.model_fields_set and body.tp is None,
    )
    return starter.start(order_id, request)


@router.post("/{order_id}/close", status_code=201)
def close_order(order_id: OrderIdIn, body: CloseIn, starter: ActionStarterDep) -> ActionOut:
    """Close the trade, or a part of it, on every account. Works with the kill switch on."""
    return starter.start(
        order_id, CloseRequest(request_key=body.request_key, fraction=body.fraction)
    )
