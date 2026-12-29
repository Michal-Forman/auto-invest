# Standard library
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List
from unittest.mock import MagicMock

# Local
from core.funding import (
    EXECUTION_MARGIN,
    T212_ORDER_RESERVE,
    ExchangeFunding,
    InsufficientFundsError,
    OneTimeFundingCheck,
    execution_margin,
    funding_status,
    one_time_funding_status,
    should_send_alert,
    should_send_recovery,
    split_by_exchange,
)

_NOW = datetime(2026, 8, 13, 9, 0, tzinfo=timezone.utc)

# Most tests model an account holding only CZK
_NO_NON_CZK = Decimal("0")

# T212 side sums to 750, BTC to 250
_DISTRIBUTION: Dict[str, Decimal] = {
    "VWCEd_EQ": Decimal("500"),
    "KKR_US_EQ": Decimal("250"),
    "BTC": Decimal("250"),
}


def _clients(t212_balance: str, coinmate_balance: str) -> tuple:
    """Build Trading212/Coinmate mocks that report the given free cash."""
    t212 = MagicMock()
    t212.balance.return_value = Decimal(t212_balance)
    coinmate = MagicMock()
    coinmate.balance.return_value = Decimal(coinmate_balance)
    return t212, coinmate


def _by_exchange(statuses: List[ExchangeFunding]) -> Dict[str, ExchangeFunding]:
    return {s.exchange: s for s in statuses}


# ---------------------------------------------------------------------------
# Tests: split_by_exchange
# ---------------------------------------------------------------------------


def test_btc_routes_to_coinmate_and_everything_else_to_t212() -> None:
    totals = split_by_exchange(_DISTRIBUTION)
    assert totals["T212"] == Decimal("750")
    assert totals["COINMATE"] == Decimal("250")


def test_portfolio_without_btc_leaves_coinmate_at_zero() -> None:
    totals = split_by_exchange({"VWCEd_EQ": Decimal("1000")})
    assert totals["COINMATE"] == Decimal("0")


# ---------------------------------------------------------------------------
# Tests: funding_status
# ---------------------------------------------------------------------------


def test_ample_cash_is_not_short() -> None:
    t212, coinmate = _clients("5000", "5000")
    statuses = funding_status(
        _DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
    )

    assert len(statuses) == 2
    assert all(not s.is_short for s in statuses)
    assert all(s.shortfall_czk == Decimal("0") for s in statuses)


def test_exactly_enough_including_margin_is_not_short() -> None:
    """T212: 750 * 1.05 * 1.015 = 799.31; Coinmate: 250 * 1.015 = 253.75 — covered
    to the haler, so the run may proceed."""
    t212, coinmate = _clients("799.31", "253.75")
    statuses = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK)
    )

    assert statuses["T212"].needed_czk == Decimal("799.31")
    assert statuses["COINMATE"].needed_czk == Decimal("253.75")
    assert not statuses["T212"].is_short
    assert not statuses["COINMATE"].is_short


def test_covers_plan_but_not_margin_is_short() -> None:
    """This is the real-world failure: enough for the plan, not for the fill."""
    t212, coinmate = _clients("750", "250")
    statuses = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK)
    )

    assert statuses["T212"].is_short
    assert statuses["T212"].shortfall_czk == Decimal("49.31")
    assert statuses["COINMATE"].shortfall_czk == Decimal("3.75")


def test_one_exchange_short_leaves_the_other_healthy() -> None:
    t212, coinmate = _clients("5000", "200")
    statuses = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK)
    )

    assert not statuses["T212"].is_short
    assert statuses["COINMATE"].is_short
    assert statuses["COINMATE"].shortfall_czk == Decimal("53.75")


def test_both_exchanges_short() -> None:
    t212, coinmate = _clients("700", "200")
    short = [
        s
        for s in funding_status(
            _DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
        if s.is_short
    ]

    assert {s.exchange for s in short} == {"T212", "COINMATE"}


def test_exchange_with_nothing_to_buy_is_skipped() -> None:
    t212, coinmate = _clients("5000", "0")
    statuses = funding_status(
        {"VWCEd_EQ": Decimal("1000")}, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
    )

    assert [s.exchange for s in statuses] == ["T212"]
    coinmate.balance.assert_not_called()


def test_runs_and_margin_scale_the_requirement() -> None:
    """The alert path asks for several runs at the user's wider buffer."""
    t212, coinmate = _clients("2000", "2000")
    statuses = _by_exchange(
        funding_status(
            _DISTRIBUTION,
            t212,
            coinmate,
            t212_non_czk_cash=_NO_NON_CZK,
            runs=2,
            margin=Decimal("1.2"),
        )
    )

    # 750 * 1.2 = 900 per run, 1800 for two runs
    assert statuses["T212"].per_run_czk == Decimal("900.00")
    assert statuses["T212"].needed_czk == Decimal("1800.00")
    assert not statuses["T212"].is_short


def test_runs_below_one_is_clamped() -> None:
    """A zero-run alert window must still check a single run, never nothing."""
    t212, coinmate = _clients("5000", "5000")
    statuses = _by_exchange(
        funding_status(
            _DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK, runs=0
        )
    )

    assert statuses["T212"].runs == 1


def test_amounts_stay_decimal_and_quantized() -> None:
    t212, coinmate = _clients("100", "100")
    status = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK)
    )["T212"]

    for value in (status.required_czk, status.needed_czk, status.shortfall_czk):
        assert isinstance(value, Decimal)
        assert value == value.quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Tests: InsufficientFundsError
# ---------------------------------------------------------------------------


def test_error_message_names_every_short_exchange() -> None:
    t212, coinmate = _clients("700", "200")
    short = [
        s
        for s in funding_status(
            _DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
        if s.is_short
    ]
    message = str(InsufficientFundsError(short))

    assert "T212" in message
    assert "COINMATE" in message
    assert "53.75" in message


def test_error_keeps_shortfalls_for_the_email() -> None:
    t212, coinmate = _clients("5000", "200")
    short = [
        s
        for s in funding_status(
            _DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
        if s.is_short
    ]
    error = InsufficientFundsError(short)

    assert [s.exchange for s in error.shortfalls] == ["COINMATE"]


# ---------------------------------------------------------------------------
# Tests: alert cadence
# ---------------------------------------------------------------------------


def test_no_alert_when_nothing_is_short() -> None:
    assert should_send_alert(set(), None, set(), _NOW) is False


def test_alerts_when_never_alerted_before() -> None:
    assert should_send_alert({"T212"}, None, set(), _NOW) is True


def test_suppresses_repeat_within_cooldown() -> None:
    yesterday = _NOW - timedelta(days=1)
    assert should_send_alert({"T212"}, yesterday, {"T212"}, _NOW) is False


def test_repeats_after_cooldown() -> None:
    four_days_ago = _NOW - timedelta(days=4)
    assert should_send_alert({"T212"}, four_days_ago, {"T212"}, _NOW) is True


def test_newly_short_exchange_bypasses_cooldown() -> None:
    """Coinmate going short must not wait for T212's cooldown to expire."""
    yesterday = _NOW - timedelta(days=1)
    assert should_send_alert({"T212", "COINMATE"}, yesterday, {"T212"}, _NOW) is True


def test_recovery_only_after_a_previous_alert() -> None:
    assert should_send_recovery(set(), {"COINMATE"}) is True
    assert should_send_recovery(set(), set()) is False
    assert should_send_recovery({"T212"}, {"T212"}) is False


def test_default_margin_is_the_exchange_execution_margin() -> None:
    t212 = ExchangeFunding(
        exchange="T212",
        required_czk=Decimal("1000"),
        available_czk=Decimal("0"),
    )
    coinmate = ExchangeFunding(
        exchange="COINMATE",
        required_czk=Decimal("1000"),
        available_czk=Decimal("0"),
    )
    assert t212.effective_margin == T212_ORDER_RESERVE * EXECUTION_MARGIN
    assert t212.needed_czk == Decimal("1065.75")
    assert coinmate.effective_margin == EXECUTION_MARGIN
    assert coinmate.needed_czk == Decimal("1015.00")


def test_explicit_margin_overrides_the_exchange_default() -> None:
    funding = ExchangeFunding(
        exchange="T212",
        required_czk=Decimal("1000"),
        available_czk=Decimal("0"),
        margin=Decimal("1.2"),
    )
    assert funding.needed_czk == Decimal("1200.00")


# ---------------------------------------------------------------------------
# Tests: T212 blocks 105 % of every market order until it fills
# ---------------------------------------------------------------------------


def test_t212_margin_covers_the_order_reserve_and_drift() -> None:
    assert execution_margin("T212") == Decimal("1.05") * Decimal("1.015")
    assert execution_margin("COINMATE") == Decimal("1.015")


def test_gate_blocks_the_run_that_lost_its_last_order() -> None:
    """The 2026-12-29 one-time run, T212 side: 71 125.91 CZK of orders against
    72 985 CZK free. That cleared a 1.5 % margin, the first seven orders then blocked
    105 % of their value and the eighth was rejected. With the reserve in the margin
    the same balance is short, so nothing is placed."""
    t212, coinmate = _clients("72985", "0")
    status = _by_exchange(
        funding_status(
            {"VWCEd_EQ": Decimal("65604.79"), "KKR_US_EQ": Decimal("5521.12")},
            t212,
            coinmate,
            t212_non_czk_cash=_NO_NON_CZK,
        )
    )["T212"]

    # the old gate would have asked for 72 192.80 and passed
    assert Decimal("71125.91") * EXECUTION_MARGIN < status.available_czk
    # every order blocked at 105 % needs 74 682.21 before any drift
    assert status.needed_czk >= Decimal("71125.91") * T212_ORDER_RESERVE
    assert status.is_short


def test_early_warning_margin_is_never_laxer_than_the_gate() -> None:
    """A balance buffer below an exchange's execution margin must not let the
    warning stay silent while the gate would block the run."""
    t212, coinmate = _clients("780", "252")
    statuses = _by_exchange(
        funding_status(
            _DISTRIBUTION,
            t212,
            coinmate,
            t212_non_czk_cash=_NO_NON_CZK,
            margin=Decimal("1.0"),
        )
    )

    assert statuses["T212"].needed_czk == Decimal("799.31")
    assert statuses["T212"].is_short
    assert statuses["COINMATE"].needed_czk == Decimal("253.75")
    assert statuses["COINMATE"].is_short


# ---------------------------------------------------------------------------
# Tests: one_time_funding_status / OneTimeFundingCheck
# ---------------------------------------------------------------------------

# T212 side: 500 one-time + 500 reserve; Coinmate side: 100 one-time + 150 reserve
_ONE_TIME: Dict[str, Decimal] = {
    "VWCEd_EQ": Decimal("500"),
    "BTC": Decimal("100"),
}
_DCA_RESERVE: Dict[str, Decimal] = {
    "VWCEd_EQ": Decimal("250"),
    "KKR_US_EQ": Decimal("250"),
    "BTC": Decimal("150"),
}


def _by_exchange_one_time(
    statuses: List[OneTimeFundingCheck],
) -> Dict[str, OneTimeFundingCheck]:
    return {s.exchange: s for s in statuses}


def test_combines_one_time_and_dca_reserve_per_exchange() -> None:
    t212, coinmate = _clients("5000", "5000")
    statuses = _by_exchange_one_time(
        one_time_funding_status(
            _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
    )

    assert statuses["T212"].one_time_czk == Decimal("500")
    assert statuses["T212"].dca_reserve_czk == Decimal("500")
    assert statuses["COINMATE"].one_time_czk == Decimal("100")
    assert statuses["COINMATE"].dca_reserve_czk == Decimal("150")


def test_needed_includes_margin_over_both_legs() -> None:
    """T212: (500 + 500) * 1.05 * 1.015 = 1065.75; Coinmate: (100 + 150) * 1.015"""
    t212, coinmate = _clients("5000", "5000")
    status = _by_exchange_one_time(
        one_time_funding_status(
            _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
    )

    assert status["T212"].needed_czk == Decimal("1065.75")
    assert status["COINMATE"].needed_czk == Decimal("253.75")


def test_shortfall_when_balance_covers_one_time_but_not_reserve() -> None:
    t212, coinmate = _clients("500", "5000")
    status = _by_exchange_one_time(
        one_time_funding_status(
            _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
        )
    )["T212"]

    assert status.is_short
    assert status.shortfall_czk == Decimal("565.75")


def test_ample_cash_covers_both_legs() -> None:
    t212, coinmate = _clients("2000", "500")
    statuses = one_time_funding_status(
        _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
    )

    assert all(not s.is_short for s in statuses)


def test_exchange_with_nothing_on_either_leg_is_skipped() -> None:
    t212, coinmate = _clients("5000", "5000")
    statuses = one_time_funding_status(
        {"VWCEd_EQ": Decimal("1000")},
        {"VWCEd_EQ": Decimal("500")},
        t212,
        coinmate,
        t212_non_czk_cash=_NO_NON_CZK,
    )

    assert [s.exchange for s in statuses] == ["T212"]
    coinmate.balance.assert_not_called()


def test_exchange_needed_only_for_dca_reserve_is_included() -> None:
    """A one-time invest that skips BTC still reserves Coinmate cash for the next DCA run."""
    t212, coinmate = _clients("5000", "5000")
    statuses = one_time_funding_status(
        {"VWCEd_EQ": Decimal("1000")},
        {"BTC": Decimal("250")},
        t212,
        coinmate,
        t212_non_czk_cash=_NO_NON_CZK,
    )

    exchanges = {s.exchange for s in statuses}
    assert exchanges == {"T212", "COINMATE"}
    coinmate.balance.assert_called_once()


def test_balance_is_fetched_once_per_exchange_not_per_leg() -> None:
    t212, coinmate = _clients("5000", "5000")
    one_time_funding_status(
        _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK
    )

    t212.balance.assert_called_once()
    coinmate.balance.assert_called_once()


def test_one_time_default_margin_is_the_exchange_execution_margin() -> None:
    t212 = OneTimeFundingCheck(
        exchange="T212",
        available_czk=Decimal("0"),
        one_time_czk=Decimal("500"),
        dca_reserve_czk=Decimal("500"),
    )
    coinmate = OneTimeFundingCheck(
        exchange="COINMATE",
        available_czk=Decimal("0"),
        one_time_czk=Decimal("500"),
        dca_reserve_czk=Decimal("500"),
    )
    assert t212.needed_czk == Decimal("1065.75")
    assert coinmate.needed_czk == Decimal("1015.00")


# ---------------------------------------------------------------------------
# Tests: T212 cash held in other currencies is not spendable through the API
# ---------------------------------------------------------------------------


def test_non_czk_cash_is_subtracted_from_the_t212_balance() -> None:
    t212, coinmate = _clients("3000", "5000")
    statuses = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=Decimal("2300"))
    )

    assert statuses["T212"].available_czk == Decimal("700")
    # Coinmate holds CZK only, so its balance is untouched
    assert statuses["COINMATE"].available_czk == Decimal("5000")


def test_spendable_t212_cash_never_goes_negative() -> None:
    """A declared amount above the reported balance means nothing is spendable."""
    t212, coinmate = _clients("1000", "5000")
    statuses = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=Decimal("2300"))
    )

    assert statuses["T212"].available_czk == Decimal("0")
    assert statuses["T212"].shortfall_czk == statuses["T212"].needed_czk


def test_gate_blocks_once_non_czk_cash_is_declared() -> None:
    """T212 reports a combined balance well above the run, but most of it is not CZK.

    With nothing declared the gate passes and T212 would reject orders part-way
    through; with the non-CZK part declared the same balances are short and nothing
    is placed.
    """
    t212, coinmate = _clients("3000", "5000")
    undeclared = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=_NO_NON_CZK)
    )
    assert not undeclared["T212"].is_short

    declared = _by_exchange(
        funding_status(_DISTRIBUTION, t212, coinmate, t212_non_czk_cash=Decimal("2500"))
    )
    assert declared["T212"].available_czk == Decimal("500")
    assert declared["T212"].is_short
    # 750 * 1.05 * 1.015 = 799.31 needed, 500 spendable
    assert declared["T212"].shortfall_czk == Decimal("299.31")


def test_one_time_check_also_subtracts_non_czk_cash() -> None:
    t212, coinmate = _clients("3000", "5000")
    statuses = {
        s.exchange: s
        for s in one_time_funding_status(
            _ONE_TIME, _DCA_RESERVE, t212, coinmate, t212_non_czk_cash=Decimal("2300")
        )
    }

    assert statuses["T212"].available_czk == Decimal("700")
