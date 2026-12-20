# Standard library
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List
from uuid import UUID

# Third-party
import pytest

# Local
from core.db.orders import Order, OrderUpdate


class TestGenerateIdempotencyKey:
    def test_same_inputs_produce_same_key(
        self, make_order: Callable[..., Order]
    ) -> None:
        order1 = make_order()
        order2 = make_order()
        assert order1.idempotency_key == order2.idempotency_key

    def test_different_run_id_produces_different_key(
        self, make_order: Callable[..., Order]
    ) -> None:
        order1 = make_order(run_id=UUID("11111111-1111-1111-1111-111111111111"))
        order2 = make_order(run_id=UUID("22222222-2222-2222-2222-222222222222"))
        assert order1.idempotency_key != order2.idempotency_key

    def test_different_quantity_produces_different_key(
        self, make_order: Callable[..., Order]
    ) -> None:
        order1 = make_order(quantity=1.0, total=100.0, total_czk=2500.0)
        order2 = make_order(quantity=2.0, total=200.0, total_czk=5000.0)
        assert order1.idempotency_key != order2.idempotency_key

    def test_key_is_64_char_hex(self, make_order: Callable[..., Order]) -> None:
        order = make_order()
        assert order.idempotency_key is not None
        assert len(order.idempotency_key) == 64
        assert all(c in "0123456789abcdef" for c in order.idempotency_key)


class TestProcessNewCoinmateData:
    def _make_data(self, **overrides: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "amount": 0.001,
            "price": 2_000_000.0,
            "fee": 50.0,
            "createdTimestamp": 1_740_992_400_000,
            "orderId": "CM123",
        }
        base.update(overrides)
        return base

    def test_filled_status_when_amount_nonzero(self) -> None:
        update = Order._process_new_coinmate_data(self._make_data(amount=0.001))
        assert update.status == "FILLED"

    def test_failed_status_when_amount_zero(self) -> None:
        update = Order._process_new_coinmate_data(
            self._make_data(amount=0, price=0.0, fee=0.0)
        )
        assert update.status == "FAILED"

    def test_filled_total_includes_the_buy_fee(self) -> None:
        """A BUY costs traded value + fee — both leave the CZK balance."""
        # filled_total = amount * price + fee = 0.001 * 2_000_000 + 50 = 2050
        update = Order._process_new_coinmate_data(
            self._make_data(amount=0.001, price=2_000_000.0, fee=50.0)
        )
        assert update.filled_total == Decimal("2050")
        assert update.filled_total_czk == Decimal("2050")

    def test_filled_total_matches_the_czk_actually_spent(self) -> None:
        """Real row from the live DB: 247.16 CZK requested, fee taken out of it."""
        update = Order._process_new_coinmate_data(
            self._make_data(amount=0.000179, price=1_372_495.0, fee=1.47405963)
        )
        assert update.filled_total == pytest.approx(
            Decimal("247.16"), abs=Decimal("0.02")
        )

    def test_timestamp_converted_to_utc_datetime(self) -> None:
        expected_dt = datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
        ts_ms = int(expected_dt.timestamp() * 1000)
        update = Order._process_new_coinmate_data(
            self._make_data(createdTimestamp=ts_ms)
        )
        assert update.filled_at == expected_dt


class TestProcessNewT212Data:
    def test_cancelled_status(self) -> None:
        item: Dict[str, Any] = {
            "order": {"status": "CANCELLED", "filledQuantity": 0.0},
        }
        update = Order._process_new_t212_data([item])
        assert update.status == "CANCELLED"

    def test_filled_status_with_fill(self) -> None:
        item: Dict[str, Any] = {
            "order": {"status": "FILLED", "filledQuantity": 2.5},
            "fill": {
                "walletImpact": {
                    "fxRate": 0.04,
                    "taxes": [{"quantity": 10.0, "currency": "CZK"}],
                    "netValue": 250.0,
                },
                "filledAt": "2026-03-03T09:00:00Z",
                "price": 100.0,
            },
        }
        update = Order._process_new_t212_data([item])
        assert update.status == "FILLED"
        assert update.fill_fx_rate == Decimal("25")  # 1 / 0.04
        assert update.filled_total_czk == Decimal("250")
        assert update.filled_total == Decimal("10")  # 250 / 25
        assert update.fee == Decimal("10")
        assert update.fee_currency == "CZK"

    def test_submitted_status_without_fill(self) -> None:
        item: Dict[str, Any] = {
            "order": {"status": "FILLED", "filledQuantity": 0.0},
        }
        update = Order._process_new_t212_data([item])
        assert update.status == "SUBMITTED"
        assert update.fill_fx_rate is None
        assert update.filled_total_czk is None
        assert update.filled_total is None

    def test_split_fills_are_merged(self) -> None:
        """Real live data: T212 filled one order as two fills, the small one without any fee."""
        order: Dict[str, Any] = {
            "id": 58419635792,
            "status": "FILLED",
            "filledQuantity": 0.013,
        }
        items: List[Dict[str, Any]] = [
            {
                "order": order,
                "fill": {
                    "quantity": 0.00047698,
                    "price": 244.55,
                    "filledAt": "2026-10-06T07:04:54.000Z",
                    "walletImpact": {
                        "netValue": 2.85,
                        "fxRate": 0.04092823,
                        "taxes": [],
                    },
                },
            },
            {
                "order": order,
                "fill": {
                    "quantity": 0.01252302,
                    "price": 244.55,
                    "filledAt": "2026-10-06T07:04:54.000Z",
                    "walletImpact": {
                        "netValue": 75.0,
                        "fxRate": 0.04089337,
                        "taxes": [{"quantity": -0.11, "currency": "CZK"}],
                    },
                },
            },
        ]
        update = Order._process_new_t212_data(items)
        assert update.status == "FILLED"
        assert update.filled_quantity == Decimal("0.013")
        assert update.filled_total_czk == Decimal("77.85")
        assert update.fee == Decimal("0.11")
        assert update.fee_currency == "CZK"
        assert update.fill_price == Decimal("244.55")
        assert update.filled_total == pytest.approx(
            Decimal("3.1836"), abs=Decimal("0.0001")
        )

    def test_fill_without_taxes_has_zero_fee(self) -> None:
        item: Dict[str, Any] = {
            "order": {"status": "FILLED", "filledQuantity": 1.0},
            "fill": {
                "walletImpact": {"fxRate": 0.04, "taxes": [], "netValue": 100.0},
                "filledAt": "2026-03-03T09:00:00Z",
                "price": 4.0,
            },
        }
        update = Order._process_new_t212_data([item])
        assert update.fee == Decimal("0")
        assert update.fee_czk == Decimal("0")


class TestFailureReason:
    def test_placement_failed_statuses(self, make_order: Callable[..., Order]) -> None:
        assert make_order(status="FAILED").failed_at_placement
        assert make_order(status="UNKNOWN").failed_at_placement
        for status in ("SUBMITTED", "FILLED", "PARTIALLY_FILLED", "CANCELLED"):
            assert not make_order(status=status).failed_at_placement

    def test_t212_detail_wins_over_the_http_error(
        self, make_order: Callable[..., Order]
    ) -> None:
        order = make_order(
            status="FAILED",
            error="400 Client Error: Bad Request for url: https://live.trading212.com/api/v0/equity/orders/market",
            response={
                "type": "/api-errors/insufficient-free-for-stocks-buy",
                "title": "Error while placing the order",
                "detail": "Insufficient funds",
                "status": 400,
            },
        )
        assert order.failure_reason == "Insufficient funds"

    def test_t212_title_when_there_is_no_detail(
        self, make_order: Callable[..., Order]
    ) -> None:
        order = make_order(
            status="FAILED", response={"title": "Error while placing the order"}
        )
        assert order.failure_reason == "Error while placing the order"

    def test_older_t212_body_with_only_a_code(
        self, make_order: Callable[..., Order]
    ) -> None:
        order = make_order(status="FAILED", response={"code": "InsufficientResources"})
        assert order.failure_reason == "InsufficientResources"

    def test_coinmate_error_message(self, make_order: Callable[..., Order]) -> None:
        order = make_order(
            status="FAILED",
            response={
                "error": True,
                "errorMessage": "Not enough account balance available",
                "data": None,
            },
        )
        assert order.failure_reason == "Not enough account balance available"

    def test_falls_back_to_error_then_to_a_placeholder(
        self, make_order: Callable[..., Order]
    ) -> None:
        assert (
            make_order(status="FAILED", error="boom", response=None).failure_reason
            == "boom"
        )
        assert (
            make_order(status="FAILED", response={"detail": "  "}).failure_reason
            == "No reason given"
        )
