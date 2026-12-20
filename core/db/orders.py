# Future
from __future__ import annotations

# Standard library
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple, cast
from uuid import UUID

# Third-party
from httpx import RequestError
from pydantic import BaseModel, Field, model_validator

# Local
from core.coinmate import Coinmate
from core.db.base import BaseDBModel, _convert_decimals
from core.db.client import supabase
from core.log import log
from core.precision import quantize_btc, quantize_czk, to_decimal
from core.settings import settings
from core.trading212 import Trading212

Currency = Literal["USD", "CZK", "EUR", "GBP", "GBX"]
Side = Literal["BUY", "SELL"]
Exchange = Literal["T212", "COINMATE"]
OrderType = Literal["MARKET", "LIMIT", "INSTANT", "QUICK"]
InstrumentType = Literal["STOCK", "ETF", "CRYPTO"]
InvestmentType = Literal["dca", "one_time"]
Status = Literal[
    "SUBMITTED",
    "FILLED",
    "PARTIALLY_FILLED",
    "CANCELLED",
    "FAILED",
    "UNKNOWN",
]

# Statuses meaning an order never made it onto the exchange. Shared by the run
# counters and the investment email so both report the same set of failures.
PLACEMENT_FAILED_STATUSES: Tuple[Status, ...] = ("FAILED", "UNKNOWN")

# Keys the exchanges use for their rejection reason, most specific first.
# T212: detail/title (current API), clarification/code (older bodies). Coinmate: errorMessage.
_REJECTION_REASON_KEYS: Tuple[str, ...] = (
    "detail",
    "title",
    "clarification",
    "code",
    "errorMessage",
)


class OrderUpdate(BaseModel):
    # --- Update ---
    status: Optional[Status] = None

    # --- Create ---
    filled_quantity: Optional[Decimal] = None
    filled_at: Optional[datetime] = None
    filled_total: Optional[Decimal] = None
    filled_total_czk: Optional[Decimal] = None
    fill_fx_rate: Optional[Decimal] = None
    fill_price: Optional[Decimal] = None

    fee_currency: Optional[Currency] = None
    fee: Optional[Decimal] = None
    fee_czk: Optional[Decimal] = None


class Order(BaseDBModel):
    # --- Identity ---
    TABLE: ClassVar[str] = "orders"
    id: Optional[UUID] = None
    user_id: Optional[str] = None
    run_id: UUID
    idempotency_key: Optional[str] = None

    # --- Context ---
    exchange: Exchange
    instrument_type: InstrumentType
    t212_ticker: str
    yahoo_symbol: str
    name: str
    investment_type: InvestmentType = "dca"

    currency: Currency
    side: Side
    order_type: OrderType
    fx_rate: Decimal

    # --- Order values ---
    price: Decimal
    quantity: Decimal
    total: Decimal
    total_czk: Decimal
    limit_price: Optional[Decimal] = None
    extended_hours: bool
    multiplier: Decimal

    # --- State ---
    status: Status = "UNKNOWN"
    external_order_id: Optional[str] = None

    submitted_at: datetime
    filled_at: Optional[datetime] = None

    filled_quantity: Optional[Decimal] = None
    fill_price: Optional[Decimal] = None
    filled_total: Optional[Decimal] = None
    filled_total_czk: Optional[Decimal] = None
    fill_fx_rate: Optional[Decimal] = None

    fee: Optional[Decimal] = None
    fee_currency: Optional[str] = None
    fee_czk: Optional[Decimal] = None

    request: Optional[dict] = None
    response: Optional[dict] = None
    error: Optional[str] = None

    created_at: Optional[datetime] = None

    @property
    def failed_at_placement(self) -> bool:
        """True when the exchange rejected this order, so nothing was bought."""
        return self.status in PLACEMENT_FAILED_STATUSES

    @property
    def failure_reason(self) -> str:
        """The exchange's own words for why it rejected this order.

        `error` only holds the HTTP error ("400 Client Error: Bad Request for url..."),
        which says nothing useful; the actual reason sits in the response body.
        """
        body: Dict[str, Any] = self.response or {}
        for key in _REJECTION_REASON_KEYS:
            value: Any = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return self.error or "No reason given"

    # -------------------------
    # Logic validation
    # -------------------------

    @model_validator(mode="after")
    def validate_business_rules(self) -> "Order":
        """Enforce business rules: LIMIT orders need limit_price, auto-generate idempotency key, normalize precision."""
        if self.order_type == "LIMIT" and self.limit_price is None:
            raise ValueError("LIMIT order must have limit_price")

        # Generate idempotency_key if not provided (It should not have been)
        if not self.idempotency_key:
            self.idempotency_key = self.generate_idempotency_key()

        # Normalize precision
        self.quantity = quantize_btc(self.quantity)
        self.total = quantize_czk(self.total)
        self.total_czk = quantize_czk(self.total_czk)

        return self

    # -------------------------
    # Helper methods for DB
    # -------------------------

    def generate_idempotency_key(self) -> str:
        """Generate a SHA-256 idempotency key from the order's identifying fields to prevent duplicate inserts."""

        raw = (
            f"{self.run_id}|"
            f"{self.exchange}|"
            f"{self.instrument_type}|"
            f"{self.t212_ticker}|"
            f"{self.side}|"
            f"{self.order_type}|"
            f"{self.quantity:.5f}|"
            f"{self.total:.2f}|"
            f"{self.limit_price if self.limit_price is not None else ''}|"
        )

        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def update_in_db(self, update_data: OrderUpdate) -> Optional[Dict[str, Any]]:
        """Apply an OrderUpdate to this order's row in Supabase. Returns the updated row dict or None."""
        if not self.id:
            raise ValueError("Cannot update order without id")

        update_fields: Dict[str, Any] = _convert_decimals(
            update_data.model_dump(mode="python", exclude_none=True)
        )

        response: Any = (
            supabase.table(self.TABLE)
            .update(update_fields)
            .eq("id", str(self.id))
            .execute()
        )

        if response.data:
            log.info("Successfully updated the order in db")
            row = cast(Dict[str, Any], response.data[0])
            for field, value in update_data.model_dump(exclude_none=True).items():
                setattr(self, field, value)
            return row

        return None

    @staticmethod
    def get_orders_for_runs(
        run_ids: List[str], user_id: Optional[str] = None
    ) -> List[Order]:
        """Fetch all orders belonging to the given run IDs."""
        if not run_ids:
            return []

        query: Any = supabase.table(Order.TABLE).select("*").in_("run_id", run_ids)
        if user_id:
            query = query.eq("user_id", user_id)
        response: Any = query.execute()

        if not response.data:
            return []

        return [Order.model_validate(row) for row in response.data]

    @staticmethod
    def get_orders(
        ticker: Optional[str] = None,
        exchange: Optional[str] = None,
        status: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> List[Order]:
        """Fetch orders with optional filters, ordered by most recent first."""
        query: Any = (
            supabase.table(Order.TABLE).select("*").order("submitted_at", desc=True)
        )

        if ticker:
            query = query.eq("t212_ticker", ticker)
        if exchange:
            query = query.eq("exchange", exchange)
        if status:
            query = query.eq("status", status)
        if user_id:
            query = query.eq("user_id", user_id)

        response: Any = query.execute()

        if not response.data:
            return []

        return [Order.model_validate(row) for row in response.data]

    @staticmethod
    def get_submitted_orders(user_id: Optional[str] = None) -> List[Order]:
        """Fetch all orders with status SUBMITTED from the database."""
        query: Any = supabase.table(Order.TABLE).select("*").eq("status", "SUBMITTED")
        if user_id:
            query = query.eq("user_id", user_id)
        response: Any = query.execute()

        if not response.data:
            return []

        return [Order.model_validate(row) for row in response.data]

    @staticmethod
    def _process_new_coinmate_data(order: Dict[str, Any]) -> OrderUpdate:
        """Parse a Coinmate trade history entry into an OrderUpdate with fill details and fees."""
        status: Status = "FILLED" if order["amount"] != 0 else "FAILED"

        ts: int = order["createdTimestamp"]
        filled_at: datetime = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)

        # A BUY costs the traded value plus the fee — Coinmate deducts both from the
        # CZK balance, so subtracting the fee would understate the cost basis.
        filled_total: Decimal = to_decimal(order["amount"]) * to_decimal(
            order["price"]
        ) + to_decimal(order["fee"])

        return OrderUpdate(
            status=status,
            filled_quantity=to_decimal(order["amount"]),
            filled_at=filled_at,
            filled_total=filled_total,
            filled_total_czk=filled_total,
            fill_fx_rate=Decimal("1"),
            fill_price=to_decimal(order["price"]),
            fee_currency="CZK",
            fee=to_decimal(order["fee"]),
            fee_czk=to_decimal(order["fee"]),
        )

    @classmethod
    def update_orders(
        cls, t212: Trading212, coinmate: Coinmate, user_id: Optional[str] = None
    ) -> None:
        """Match all SUBMITTED orders against T212/Coinmate trade history and update their fill status in the DB."""
        orders_to_update: List[Order] = Order.get_submitted_orders(user_id=user_id)

        if not orders_to_update:
            log.info("No submitted orders to update")
            return

        coinmate_history_data: Dict[str, Any] = coinmate.user_trades()
        t212_history_data: List[Dict[str, Any]] = (
            t212.orders() if settings.env == "prod" else t212.orders_page()
        )
        updated_orders: List[Order] = []
        pending_orders: List[Order] = []
        unresolved_orders: List[Order] = []

        coinmate_res = coinmate_history_data.get("res") or {}
        if coinmate_res.get("error") is not False:
            raise RequestError("Failed to get Coinmate history data")

        if t212_history_data is None:
            raise RequestError("Failed to get T212 history data")

        for order in orders_to_update:
            order_update: Optional[OrderUpdate] = None

            if order.t212_ticker == "BTC":
                orders: List[Dict[str, Any]] = coinmate_res.get("data") or []
                matched_order: Optional[Dict[str, Any]] = next(
                    (
                        o
                        for o in orders
                        if str(o["orderId"]) == str(order.external_order_id)
                    ),
                    None,
                )
                if matched_order:
                    order_update = cls._process_new_coinmate_data(matched_order)
                else:
                    log.warning(
                        f"No matching Coinmate order found for {order.external_order_id} ({order.t212_ticker})"
                    )
                    unresolved_orders.append(order)

            else:
                # T212 returns one history item per fill, so a split order appears
                # several times and every fill must be merged.
                matched_items: List[Dict[str, Any]] = [
                    item
                    for item in t212_history_data
                    if str(item["order"]["id"]) == str(order.external_order_id)
                ]
                if matched_items:
                    order_update = cls._process_new_t212_data(matched_items)
                elif order.external_order_id:
                    equity_resp: Dict[str, Any] = t212.equity_order(
                        int(order.external_order_id)
                    )
                    if equity_resp.get("err") is None:
                        log.info(
                            f"Order {order.external_order_id} ({order.t212_ticker}) is still pending on T212"
                        )
                        pending_orders.append(order)
                    else:
                        log.warning(
                            f"No matching order found for {order.external_order_id} ({order.t212_ticker})"
                        )
                        unresolved_orders.append(order)
                else:
                    log.warning(
                        f"No matching order found and no external_order_id for {order.t212_ticker}"
                    )
                    unresolved_orders.append(order)

            if order_update:
                try:
                    order.update_in_db(order_update)
                    log.info(
                        f"Successfully updated order {order.external_order_id} ({order.t212_ticker})"
                    )
                    updated_orders.append(order)
                except Exception as e:
                    log.error(
                        f"Failed to update order {order.id} ({order.t212_ticker}): {e}"
                    )

        log.info(
            f"Orders updated: {len(updated_orders)}, pending: {len(pending_orders)}, unresolved: {len(unresolved_orders)}"
        )

    @staticmethod
    def _process_new_t212_data(items: List[Dict[str, Any]]) -> OrderUpdate:
        """Merge the T212 history items of one order (one per fill) into an OrderUpdate with fill details, fees, and FX rate."""
        order: Dict[str, Any] = items[0]["order"]
        fills: List[Dict[str, Any]] = [i["fill"] for i in items if i.get("fill")]

        status: Status
        if order["status"] == "CANCELLED":
            status = "CANCELLED"
        elif fills:
            status = "FILLED"
        else:
            status = "SUBMITTED"

        if fills:
            filled_at = max(f["filledAt"] for f in fills if f.get("filledAt"))
            filled_total_czk: Decimal = sum(
                (to_decimal(f["walletImpact"]["netValue"]) for f in fills),
                Decimal("0"),
            )
            # fxRate is instrument currency per CZK, so this sums the instrument-currency value
            filled_total_d: Decimal = sum(
                (
                    to_decimal(f["walletImpact"]["netValue"])
                    * to_decimal(f["walletImpact"]["fxRate"])
                    for f in fills
                ),
                Decimal("0"),
            )
            fill_fx_rate: Decimal = (
                filled_total_czk / filled_total_d
                if filled_total_d
                else Decimal("1") / to_decimal(fills[0]["walletImpact"]["fxRate"])
            )

            # Small fills can carry no conversion fee at all (empty taxes list)
            taxes: List[Dict[str, Any]] = [
                t for f in fills for t in f["walletImpact"].get("taxes") or []
            ]
            fee: Decimal = sum(
                (abs(to_decimal(t["quantity"])) for t in taxes), Decimal("0")
            )
            fee_currency: Optional[Currency] = taxes[0]["currency"] if taxes else "CZK"
            fee_czk: Optional[Decimal] = fee if fee_currency == "CZK" else None

            priced: List[Dict[str, Any]] = [
                f for f in fills if f.get("price") is not None and f.get("quantity")
            ]
            priced_qty: Decimal = sum(
                (to_decimal(f["quantity"]) for f in priced), Decimal("0")
            )
            fill_price: Optional[Decimal]
            if len(fills) == 1 and fills[0].get("price") is not None:
                fill_price = to_decimal(fills[0]["price"])
            elif priced_qty > 0:
                fill_price = (
                    sum(
                        (
                            to_decimal(f["price"]) * to_decimal(f["quantity"])
                            for f in priced
                        ),
                        Decimal("0"),
                    )
                    / priced_qty
                )
            else:
                fill_price = None
        else:
            filled_at = None
            fill_fx_rate = None  # type: ignore[assignment]
            fee = None  # type: ignore[assignment]
            fee_currency = None
            fee_czk = None
            filled_total_czk = None  # type: ignore[assignment]
            filled_total_d = None  # type: ignore[assignment]
            fill_price = None

        return OrderUpdate(
            status=status,
            filled_quantity=to_decimal(order["filledQuantity"]),
            filled_at=filled_at,
            filled_total=filled_total_d,
            filled_total_czk=filled_total_czk,
            fill_fx_rate=fill_fx_rate,
            fill_price=fill_price,
            fee_currency=fee_currency,
            fee=fee,
            fee_czk=fee_czk,
        )
