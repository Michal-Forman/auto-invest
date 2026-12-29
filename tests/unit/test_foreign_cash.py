# Standard library
from dataclasses import replace
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

# Third-party
import pytest
from pytest_mock import MockerFixture

# Local
from core.db.users import UserRecord
from core.foreign_cash import (
    ForeignCashUnknownError,
    apply_transactions,
    non_czk_cash_czk,
    stored_non_czk_cash_czk,
    sync_foreign_cash,
    value_in_czk,
)
from core.settings import PortfolioSettings
from tests.conftest import _TEST_USER_RECORD


def _tx(
    type_: str, amount: float, currency: str, reference: str = "ref"
) -> Dict[str, Any]:
    """Build a transaction the way T212's history/transactions returns it."""
    return {
        "type": type_,
        "amount": amount,
        "currency": currency,
        "reference": reference,
        "dateTime": "2026-12-29T08:00:23.902Z",
    }


def _t212(items: List[Dict[str, Any]], reached_cursor: bool) -> MagicMock:
    t212 = MagicMock()
    t212.transactions_until.return_value = (items, reached_cursor)
    return t212


def _user(
    ledger: Optional[Dict[str, str]] = None, cursor: Optional[str] = None
) -> UserRecord:
    return replace(
        _TEST_USER_RECORD, t212_foreign_cash=ledger, t212_foreign_cash_cursor=cursor
    )


@pytest.fixture
def mock_save(mocker: MockerFixture) -> MagicMock:
    return mocker.patch("core.foreign_cash.UserRecord.save_t212_foreign_cash")


# ---------------------------------------------------------------------------
# Tests: apply_transactions
# ---------------------------------------------------------------------------


class TestApplyTransactions:
    def test_sums_every_type_per_currency(self) -> None:
        """The real origin of the account's HUF and USD cash: one-off deposits,
        their fees and daily interest."""
        balances = apply_transactions(
            {},
            [
                _tx("INTEREST_ON_FREE_CASH", 1.38, "HUF"),
                _tx("INTEREST_ON_FREE_CASH", 0.01, "USD"),
                _tx("DEPOSIT", 42.25, "USD"),
                _tx("FEE", -0.06, "USD"),
                _tx("FEE", -24.3, "HUF"),
                _tx("DEPOSIT", 16203.31, "HUF"),
            ],
        )

        assert balances == {"HUF": Decimal("16180.39"), "USD": Decimal("42.20")}

    def test_ignores_the_primary_currency(self) -> None:
        balances = apply_transactions(
            {},
            [_tx("DEPOSIT", 68900.0, "CZK"), _tx("INTEREST_ON_FREE_CASH", 6.07, "CZK")],
        )

        assert balances == {}

    def test_adds_to_existing_balances_without_mutating_them(self) -> None:
        existing = {"HUF": Decimal("17148.91")}

        balances = apply_transactions(
            existing, [_tx("INTEREST_ON_FREE_CASH", 1.39, "HUF")]
        )

        assert balances == {"HUF": Decimal("17150.30")}
        assert existing == {"HUF": Decimal("17148.91")}

    def test_withdrawal_reduces_and_a_zeroed_currency_is_dropped(self) -> None:
        balances = apply_transactions(
            {"USD": Decimal("49.26"), "HUF": Decimal("100")},
            [_tx("WITHDRAW", -49.26, "USD")],
        )

        assert balances == {"HUF": Decimal("100")}

    def test_floats_do_not_accumulate_binary_error(self) -> None:
        balances = apply_transactions(
            {}, [_tx("INTEREST_ON_FREE_CASH", 0.1, "USD") for _ in range(10)]
        )

        assert balances == {"USD": Decimal("1.0")}

    def test_entries_without_currency_or_amount_are_skipped(self) -> None:
        balances = apply_transactions(
            {}, [{"type": "DEPOSIT", "amount": 5.0}, {"type": "FEE", "currency": "USD"}]
        )

        assert balances == {}


# ---------------------------------------------------------------------------
# Tests: sync_foreign_cash
# ---------------------------------------------------------------------------


class TestSyncForeignCash:
    def test_first_sync_builds_the_ledger_from_the_whole_history(
        self, mock_save: MagicMock
    ) -> None:
        t212 = _t212(
            [
                _tx("INTEREST_ON_FREE_CASH", 1.39, "HUF", "newest"),
                _tx("DEPOSIT", 100.0, "CZK", "mid"),
                _tx("DEPOSIT", 16203.31, "HUF", "oldest"),
            ],
            reached_cursor=False,
        )

        balances = sync_foreign_cash(_user(), t212)

        t212.transactions_until.assert_called_once_with(None)
        assert balances == {"HUF": Decimal("16204.70")}
        mock_save.assert_called_once_with(
            _TEST_USER_RECORD.id, {"HUF": "16204.70"}, "newest"
        )

    def test_later_sync_adds_only_what_is_newer_than_the_cursor(
        self, mock_save: MagicMock
    ) -> None:
        t212 = _t212(
            [
                _tx("INTEREST_ON_FREE_CASH", 1.38, "HUF", "day-2"),
                _tx("INTEREST_ON_FREE_CASH", 0.01, "USD", "day-2-usd"),
            ],
            reached_cursor=True,
        )
        user = _user({"HUF": "17148.91", "USD": "49.26"}, cursor="day-1")

        balances = sync_foreign_cash(user, t212)

        t212.transactions_until.assert_called_once_with("day-1")
        assert balances == {"HUF": Decimal("17150.29"), "USD": Decimal("49.27")}
        mock_save.assert_called_once_with(
            user.id, {"HUF": "17150.29", "USD": "49.27"}, "day-2"
        )

    def test_nothing_new_returns_the_stored_ledger_without_writing(
        self, mock_save: MagicMock
    ) -> None:
        user = _user({"HUF": "17148.91"}, cursor="day-1")

        balances = sync_foreign_cash(user, _t212([], reached_cursor=True))

        assert balances == {"HUF": Decimal("17148.91")}
        mock_save.assert_not_called()

    def test_only_czk_transactions_still_advance_the_cursor(
        self, mock_save: MagicMock
    ) -> None:
        """Otherwise every later sync would re-read the same CZK deposits."""
        user = _user({"HUF": "17148.91"}, cursor="day-1")
        t212 = _t212([_tx("DEPOSIT", 100.0, "CZK", "day-2")], reached_cursor=True)

        balances = sync_foreign_cash(user, t212)

        assert balances == {"HUF": Decimal("17148.91")}
        mock_save.assert_called_once_with(user.id, {"HUF": "17148.91"}, "day-2")

    def test_lost_cursor_rebuilds_instead_of_double_counting(
        self, mock_save: MagicMock
    ) -> None:
        """When the cursor is not found the fetch covered the entire history, so the
        stored balances must be replaced, not added to."""
        user = _user({"HUF": "17148.91"}, cursor="gone")
        t212 = _t212(
            [
                _tx("INTEREST_ON_FREE_CASH", 1.0, "HUF", "newest"),
                _tx("DEPOSIT", 500.0, "HUF", "oldest"),
            ],
            reached_cursor=False,
        )

        balances = sync_foreign_cash(user, t212)

        assert balances == {"HUF": Decimal("501.0")}
        mock_save.assert_called_once_with(user.id, {"HUF": "501.0"}, "newest")

    def test_account_with_no_foreign_cash_is_known_empty(
        self, mock_save: MagicMock
    ) -> None:
        t212 = _t212([_tx("DEPOSIT", 100.0, "CZK", "only")], reached_cursor=False)

        balances = sync_foreign_cash(_user(), t212)

        assert balances == {}
        mock_save.assert_called_once_with(_TEST_USER_RECORD.id, {}, "only")

    def test_t212_failure_falls_back_to_the_stored_ledger(
        self, mock_save: MagicMock
    ) -> None:
        t212 = MagicMock()
        t212.transactions_until.side_effect = RuntimeError("429")
        user = _user({"USD": "49.26"}, cursor="day-1")

        assert sync_foreign_cash(user, t212) == {"USD": Decimal("49.26")}
        mock_save.assert_not_called()

    def test_t212_failure_with_no_ledger_yet_is_unknown(
        self, mock_save: MagicMock
    ) -> None:
        t212 = MagicMock()
        t212.transactions_until.side_effect = RuntimeError("down")

        assert sync_foreign_cash(_user(), t212) is None

    def test_failed_write_still_returns_the_fresh_balances(
        self, mock_save: MagicMock
    ) -> None:
        mock_save.side_effect = RuntimeError("supabase down")
        user = _user({"HUF": "100"}, cursor="day-1")
        t212 = _t212([_tx("DEPOSIT", 50.0, "HUF", "day-2")], reached_cursor=True)

        assert sync_foreign_cash(user, t212) == {"HUF": Decimal("150.0")}

    def test_user_without_t212_has_nothing_to_track(self, mock_save: MagicMock) -> None:
        t212 = MagicMock()
        user = replace(_user(), trading212_enabled=False)

        assert sync_foreign_cash(user, t212) == {}
        t212.transactions_until.assert_not_called()
        mock_save.assert_not_called()


# ---------------------------------------------------------------------------
# Tests: valuation
# ---------------------------------------------------------------------------


@pytest.fixture
def fx(mocker: MockerFixture) -> MagicMock:
    rates = {"HUF": Decimal("0.0669"), "USD": Decimal("22.95")}
    return mocker.patch(
        "core.foreign_cash.Instruments.get_fx_rate_to_czk",
        side_effect=lambda currency: rates[currency],
    )


class TestValuation:
    def test_values_each_currency_at_its_rate(self, fx: MagicMock) -> None:
        """The account on 2026-12-29: about 2 277 CZK that orders cannot spend."""
        value = value_in_czk({"HUF": Decimal("17148.91"), "USD": Decimal("49.26")})

        assert value == Decimal("17148.91") * Decimal("0.0669") + Decimal(
            "49.26"
        ) * Decimal("22.95")
        assert Decimal("2270") < value < Decimal("2285")

    def test_empty_ledger_is_zero_without_any_fx_lookup(self, fx: MagicMock) -> None:
        assert value_in_czk({}) == Decimal("0")
        fx.assert_not_called()

    def test_overdrawn_currency_does_not_add_spendable_czk(self, fx: MagicMock) -> None:
        assert value_in_czk({"USD": Decimal("-10"), "HUF": Decimal("1000")}) == Decimal(
            "66.9000"
        )

    def test_manual_amount_wins_over_the_ledger(self, fx: MagicMock) -> None:
        assert non_czk_cash_czk(Decimal("300"), {"USD": Decimal("49.26")}) == Decimal(
            "300"
        )
        fx.assert_not_called()

    def test_manual_zero_is_an_explicit_override(self, fx: MagicMock) -> None:
        assert non_czk_cash_czk(Decimal("0"), {"USD": Decimal("49.26")}) == Decimal("0")

    def test_ledger_is_used_when_nothing_is_declared(self, fx: MagicMock) -> None:
        assert non_czk_cash_czk(None, {"USD": Decimal("100")}) == Decimal("2295.00")

    def test_unknown_ledger_raises_rather_than_assume_zero(self) -> None:
        with pytest.raises(ForeignCashUnknownError, match="other currencies"):
            non_czk_cash_czk(None, None)

    def test_interactive_variant_tolerates_an_unsynced_ledger(self) -> None:
        assert stored_non_czk_cash_czk(None, None) == Decimal("0")

    def test_interactive_variant_otherwise_matches_the_strict_one(
        self, fx: MagicMock
    ) -> None:
        assert stored_non_czk_cash_czk(None, {"USD": Decimal("100")}) == Decimal(
            "2295.00"
        )
        assert stored_non_czk_cash_czk(Decimal("300"), None) == Decimal("300")


# ---------------------------------------------------------------------------
# Tests: the ledger's way from the DB row into the settings
# ---------------------------------------------------------------------------


class TestLedgerLoading:
    def test_row_columns_land_on_the_user_record(self) -> None:
        row: Dict[str, Any] = {
            "id": "u1",
            "t212_foreign_cash": {"HUF": "17148.91", "USD": "49.26"},
            "t212_foreign_cash_cursor": "newest",
        }

        user = UserRecord._from_row(row)

        assert user.t212_foreign_cash == {"HUF": "17148.91", "USD": "49.26"}
        assert user.t212_foreign_cash_cursor == "newest"

    def test_unsynced_row_is_none_not_empty(self) -> None:
        user = UserRecord._from_row({"id": "u1"})

        assert user.t212_foreign_cash is None
        assert user.t212_foreign_cash_cursor is None

    def test_settings_parse_the_ledger_to_decimals(self) -> None:
        portfolio = PortfolioSettings.from_user(
            _user({"HUF": "17148.91", "USD": "49.26"}, cursor="newest")
        )

        assert portfolio.t212_foreign_cash == {
            "HUF": Decimal("17148.91"),
            "USD": Decimal("49.26"),
        }

    def test_settings_keep_unset_values_as_none(self) -> None:
        """None must survive: it means "track automatically" for the manual amount
        and "never synced" for the ledger, neither of which is zero."""
        portfolio = PortfolioSettings.from_user(_user())

        assert portfolio.t212_non_czk_cash is None
        assert portfolio.t212_foreign_cash is None

    def test_settings_keep_a_manual_zero(self) -> None:
        portfolio = PortfolioSettings.from_user(replace(_user(), t212_non_czk_cash=0.0))

        assert portfolio.t212_non_czk_cash == Decimal("0.0")

    def test_save_writes_ledger_and_cursor_in_one_update(
        self, mocker: MockerFixture
    ) -> None:
        mock_supabase = mocker.patch("core.db.users.supabase")

        UserRecord.save_t212_foreign_cash("u1", {"HUF": "17148.91"}, "newest")

        mock_supabase.table.assert_called_once_with("users")
        mock_supabase.table.return_value.update.assert_called_once_with(
            {
                "t212_foreign_cash": {"HUF": "17148.91"},
                "t212_foreign_cash_cursor": "newest",
            }
        )
        mock_supabase.table.return_value.update.return_value.eq.assert_called_once_with(
            "id", "u1"
        )
