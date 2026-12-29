# Standard library
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Dict, List, Optional, Set

# Local
from core.coinmate import Coinmate
from core.precision import quantize_czk
from core.trading212 import Trading212

# Market prices drift between the yfinance quote used for sizing and the actual
# fill, and T212 adds an FX conversion fee on non-CZK instruments. Require a
# little more cash than the plan asks for so a run is never rejected mid-way.
EXECUTION_MARGIN = Decimal("1.015")

# Until a quantity market order fills, T212 blocks about 105 % of its estimated
# value (measured: two pending orders worth 10 124 CZK held 10 633 CZK). Orders are
# placed back to back and stay unfilled for seconds to minutes even on an open
# market, and for hours on a closed one, so every order of a run has to fit while
# all the earlier ones are still blocked at that rate. The surplus is released as
# the orders fill.
T212_ORDER_RESERVE = Decimal("1.05")

# Don't repeat the same warning every day while the user arranges a transfer.
ALERT_COOLDOWN_DAYS = 3

T212_EXCHANGE = "T212"
COINMATE_EXCHANGE = "COINMATE"

# Cash each exchange needs per CZK of planned orders for a run to go through whole.
_EXECUTION_MARGINS: Dict[str, Decimal] = {
    T212_EXCHANGE: T212_ORDER_RESERVE * EXECUTION_MARGIN,
    COINMATE_EXCHANGE: EXECUTION_MARGIN,
}


def execution_margin(exchange: str) -> Decimal:
    """Return the cash multiple an exchange needs to accept every order of a run."""
    return _EXECUTION_MARGINS.get(exchange, EXECUTION_MARGIN)


@dataclass(frozen=True)
class ExchangeFunding:
    """How much cash a single exchange needs versus what it holds.

    `runs` and `margin` let the same type express two questions: the hard gate
    ("can this one run be paid for at all", runs=1 with the exchange's execution
    margin) and the early warning ("is the next week covered comfortably", runs=N
    with the user's balance_buffer).
    """

    exchange: str
    required_czk: Decimal
    available_czk: Decimal
    runs: int = 1
    # None means the exchange's own execution margin
    margin: Optional[Decimal] = None

    @property
    def effective_margin(self) -> Decimal:
        """The margin in force: the explicit one, else the exchange's own."""
        if self.margin is not None:
            return self.margin
        return execution_margin(self.exchange)

    @property
    def per_run_czk(self) -> Decimal:
        """Cash one run costs on this exchange, including the margin."""
        return quantize_czk(self.required_czk * self.effective_margin)

    @property
    def needed_czk(self) -> Decimal:
        """Cash required to cover `runs` runs, including the margin."""
        return quantize_czk(self.per_run_czk * self.runs)

    @property
    def shortfall_czk(self) -> Decimal:
        """How much cash is missing. Zero when the exchange can cover the run."""
        return max(Decimal("0"), quantize_czk(self.needed_czk - self.available_czk))

    @property
    def is_short(self) -> bool:
        """True when this exchange cannot cover its share of the run."""
        return self.shortfall_czk > Decimal("0")


@dataclass(frozen=True)
class OneTimeFundingCheck:
    """How much cash a single exchange needs to cover a one-time invest plus a
    reserve for the next regular DCA run, versus what it holds right now."""

    exchange: str
    available_czk: Decimal
    one_time_czk: Decimal
    dca_reserve_czk: Decimal
    # None means the exchange's own execution margin
    margin: Optional[Decimal] = None

    @property
    def effective_margin(self) -> Decimal:
        """The margin in force: the explicit one, else the exchange's own."""
        if self.margin is not None:
            return self.margin
        return execution_margin(self.exchange)

    @property
    def needed_czk(self) -> Decimal:
        """Cash required to cover both legs, including the margin."""
        return quantize_czk(
            (self.one_time_czk + self.dca_reserve_czk) * self.effective_margin
        )

    @property
    def shortfall_czk(self) -> Decimal:
        """How much cash is missing. Zero when the exchange can cover both legs."""
        return max(Decimal("0"), quantize_czk(self.needed_czk - self.available_czk))

    @property
    def is_short(self) -> bool:
        """True when this exchange cannot cover the one-time invest plus DCA reserve."""
        return self.shortfall_czk > Decimal("0")


class InsufficientFundsError(RuntimeError):
    """Raised before any order is placed when an exchange cannot cover the run."""

    def __init__(self, shortfalls: List[ExchangeFunding]) -> None:
        self.shortfalls = shortfalls
        super().__init__(self._describe(shortfalls))

    @staticmethod
    def _describe(shortfalls: List[ExchangeFunding]) -> str:
        """Build a human-readable message naming every underfunded exchange."""
        return "; ".join(
            f"Insufficient funds on {f.exchange}: need {f.needed_czk} CZK, "
            f"have {quantize_czk(f.available_czk)} (short {f.shortfall_czk})"
            for f in shortfalls
        )


def split_by_exchange(cash_distribution: Dict[str, Decimal]) -> Dict[str, Decimal]:
    """Sum a cash distribution per exchange, mirroring how Executor routes orders."""
    totals: Dict[str, Decimal] = {
        T212_EXCHANGE: Decimal("0"),
        COINMATE_EXCHANGE: Decimal("0"),
    }
    for ticker, amount in cash_distribution.items():
        exchange = COINMATE_EXCHANGE if ticker == "BTC" else T212_EXCHANGE
        totals[exchange] += amount
    return totals


def t212_spendable_czk(t212: Trading212, non_czk_cash: Decimal) -> Decimal:
    """CZK cash that T212 will actually let an API order spend.

    `availableToTrade` is a single figure for the whole account, valued in CZK, and it
    counts cash held in other currencies. API orders execute only in the account's
    primary currency, so that cash cannot fund them: the gate can pass on the combined
    figure and T212 then rejects orders once the CZK part runs out. The API exposes no
    per-currency split, so the non-CZK part comes from core.foreign_cash (a ledger
    built from the transaction history, or a manual override) and is taken off here.
    """
    return max(Decimal("0"), t212.balance() - non_czk_cash)


def funding_status(
    cash_distribution: Dict[str, Decimal],
    t212: Trading212,
    coinmate: Coinmate,
    *,
    t212_non_czk_cash: Decimal,
    runs: int = 1,
    margin: Optional[Decimal] = None,
) -> List[ExchangeFunding]:
    """Compare each exchange's live free cash against what `runs` runs would spend there.

    Exchanges with nothing to buy are left out entirely, so a portfolio without BTC
    never touches Coinmate. `t212_non_czk_cash` is required so no caller can check
    funding against T212's combined, partly unspendable figure by accident.

    Without `margin` each exchange is held to its own execution margin. A caller's
    wider margin (the early warning's balance buffer) replaces it, but never lowers
    it: a warning that is laxer than the gate would stay silent before a blocked run.
    """
    required: Dict[str, Decimal] = split_by_exchange(cash_distribution)
    balance_getters = {
        T212_EXCHANGE: lambda: t212_spendable_czk(t212, t212_non_czk_cash),
        COINMATE_EXCHANGE: coinmate.balance,
    }

    statuses: List[ExchangeFunding] = []
    for exchange, get_balance in balance_getters.items():
        if required[exchange] <= Decimal("0"):
            continue
        statuses.append(
            ExchangeFunding(
                exchange=exchange,
                required_czk=quantize_czk(required[exchange]),
                available_czk=get_balance(),
                runs=max(1, runs),
                margin=(
                    max(margin, execution_margin(exchange))
                    if margin is not None
                    else None
                ),
            )
        )

    return statuses


def one_time_funding_status(
    one_time_distribution: Dict[str, Decimal],
    dca_reserve_distribution: Dict[str, Decimal],
    t212: Trading212,
    coinmate: Coinmate,
    *,
    t212_non_czk_cash: Decimal,
) -> List[OneTimeFundingCheck]:
    """Compare each exchange's live free cash against a one-time invest plus a
    reserve for the next regular DCA run.

    Exchanges with nothing needed on either leg are left out entirely, so a
    portfolio without BTC never touches Coinmate.
    """
    one_time_required = split_by_exchange(one_time_distribution)
    dca_required = split_by_exchange(dca_reserve_distribution)
    balance_getters = {
        T212_EXCHANGE: lambda: t212_spendable_czk(t212, t212_non_czk_cash),
        COINMATE_EXCHANGE: coinmate.balance,
    }

    statuses: List[OneTimeFundingCheck] = []
    for exchange, get_balance in balance_getters.items():
        one_time_czk = one_time_required[exchange]
        dca_czk = dca_required[exchange]
        if one_time_czk <= Decimal("0") and dca_czk <= Decimal("0"):
            continue
        statuses.append(
            OneTimeFundingCheck(
                exchange=exchange,
                available_czk=get_balance(),
                one_time_czk=quantize_czk(one_time_czk),
                dca_reserve_czk=quantize_czk(dca_czk),
            )
        )

    return statuses


def should_send_alert(
    short_exchanges: Set[str],
    last_alert_at: Optional[datetime],
    last_alert_exchanges: Set[str],
    now: datetime,
) -> bool:
    """Decide whether to send a low-funds warning.

    Alerts repeat at most once every ALERT_COOLDOWN_DAYS, but an exchange that
    has newly gone short bypasses the cooldown so it is never held back.
    """
    if not short_exchanges:
        return False
    if last_alert_at is None:
        return True
    if short_exchanges != last_alert_exchanges:
        return True
    return now - last_alert_at >= timedelta(days=ALERT_COOLDOWN_DAYS)


def should_send_recovery(
    short_exchanges: Set[str], last_alert_exchanges: Set[str]
) -> bool:
    """Return True when everything is funded again after a previous warning."""
    return not short_exchanges and bool(last_alert_exchanges)


if __name__ == "__main__":
    from core.db.users import UserRecord
    from core.instruments import Instruments
    from core.settings import UserSettings

    _user = UserRecord.get_cron_users()[0]
    _us = UserSettings.from_user(_user)
    _t212 = Trading212(_us.t212_id_key, _us.t212_private_key, env=_us.env)
    _coinmate = Coinmate(
        _us.coinmate_client_id or 0, _us.coinmate_public_key, _us.coinmate_private_key
    )
    _instruments = Instruments(
        t212=_t212, coinmate=_coinmate, portfolio_settings=_us.portfolio
    )
    _distribution = _instruments.distribute_cash()["cash_distribution"]

    from core.foreign_cash import stored_non_czk_cash_czk

    _non_czk: Decimal = stored_non_czk_cash_czk(
        _us.portfolio.t212_non_czk_cash, _us.portfolio.t212_foreign_cash
    )
    print(
        f"T212 availableToTrade={quantize_czk(_t212.balance())} "
        f"non-CZK cash={quantize_czk(_non_czk)} "
        f"(manual={_us.portfolio.t212_non_czk_cash}, "
        f"ledger={_us.portfolio.t212_foreign_cash})"
    )
    for _status in funding_status(
        _distribution,
        _t212,
        _coinmate,
        t212_non_czk_cash=_non_czk,
    ):
        _verdict = f"SHORT by {_status.shortfall_czk}" if _status.is_short else "OK"
        print(
            f"{_status.exchange:<10} required={_status.required_czk:>8} "
            f"needed={_status.needed_czk:>8} available={quantize_czk(_status.available_czk):>9}  {_verdict}"
        )
