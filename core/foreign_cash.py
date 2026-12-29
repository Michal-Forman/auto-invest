# Standard library
from decimal import Decimal
from typing import Any, Dict, List, Optional

# Local
from core.db.users import UserRecord
from core.instruments import Instruments
from core.log import log
from core.precision import to_decimal
from core.trading212 import Trading212

# Tracks the cash a Trading 212 account holds in currencies other than CZK.
#
# T212 reports a single `availableToTrade` figure valued in CZK that includes cash
# held in other currencies, yet API orders can only spend the CZK part. The API has
# no per-currency balance, but every entry of the cash transaction history carries
# its currency, so the balance of a foreign currency is the sum of its entries. That
# sum is kept per user and advanced by the transactions that appeared since the
# last sync, because reading the whole history takes minutes under T212's rate limit.
#
# Known blind spot: only cash movements that show up in the transaction history are
# seen. A currency exchange or a manual purchase paid from a foreign-currency balance
# inside the T212 app may not be, which is why users.t212_non_czk_cash stays
# available as a manual override.

PRIMARY_CURRENCY = "CZK"


class ForeignCashUnknownError(RuntimeError):
    """Raised when the non-CZK cash is needed but has never been established."""


def apply_transactions(
    balances: Dict[str, Decimal], transactions: List[Dict[str, Any]]
) -> Dict[str, Decimal]:
    """Return `balances` advanced by the non-CZK entries of `transactions`.

    Amounts are signed in the T212 response (withdrawals and fees are negative), so
    every transaction type is handled by plain addition. Currencies that net to zero
    are dropped.
    """
    result: Dict[str, Decimal] = dict(balances)
    for transaction in transactions:
        currency: Optional[str] = transaction.get("currency")
        amount: Any = transaction.get("amount")
        if not currency or currency == PRIMARY_CURRENCY or amount is None:
            continue
        result[currency] = result.get(currency, Decimal("0")) + to_decimal(amount)

    return {currency: amount for currency, amount in result.items() if amount != 0}


def _stored_balances(user: UserRecord) -> Optional[Dict[str, Decimal]]:
    """Parse the ledger stored on the user row. None means it was never synced."""
    if user.t212_foreign_cash is None:
        return None
    return {
        currency: to_decimal(amount)
        for currency, amount in user.t212_foreign_cash.items()
    }


def sync_foreign_cash(
    user: UserRecord, t212: Trading212
) -> Optional[Dict[str, Decimal]]:
    """Bring the user's foreign-cash ledger up to date and return it.

    Reads only the transactions newer than the stored cursor; the first sync, or one
    whose cursor can no longer be found, rebuilds the ledger from the whole history.
    Never raises: when T212 cannot be reached the last stored ledger is returned,
    which is None if there has never been one.
    """
    if not user.trading212_enabled:
        return {}

    stored: Optional[Dict[str, Decimal]] = _stored_balances(user)
    cursor: Optional[str] = (
        user.t212_foreign_cash_cursor if stored is not None else None
    )

    try:
        fetched = t212.transactions_until(cursor)
    except Exception as e:
        log.error(f"T212 foreign cash sync failed for {user.id}: {e}")
        return stored
    new_transactions: List[Dict[str, Any]] = fetched[0]
    reached_cursor: bool = fetched[1]

    if stored is not None and reached_cursor and not new_transactions:
        return stored

    # Without the cursor the fetch covered the whole history, so the stored ledger
    # is superseded rather than added to.
    base: Dict[str, Decimal] = stored if stored is not None and reached_cursor else {}
    balances: Dict[str, Decimal] = apply_transactions(base, new_transactions)
    new_cursor: Optional[str] = (
        new_transactions[0].get("reference") if new_transactions else cursor
    )

    try:
        UserRecord.save_t212_foreign_cash(
            user.id,
            {currency: str(amount) for currency, amount in balances.items()},
            new_cursor,
        )
    except Exception as e:
        # The balances are still right for this run; the next sync simply redoes
        # the same increment from the old cursor.
        log.error(f"Failed to store T212 foreign cash ledger for {user.id}: {e}")

    log.info(f"T212 foreign cash for {user.id}: {balances or 'none'}")
    return balances


def value_in_czk(balances: Dict[str, Decimal]) -> Decimal:
    """Value foreign-currency balances in CZK at the current FX rates.

    An overdrawn currency counts as zero: it cannot make more CZK spendable.
    """
    return sum(
        (
            amount * Instruments.get_fx_rate_to_czk(currency)
            for currency, amount in balances.items()
            if amount > 0
        ),
        Decimal("0"),
    )


def non_czk_cash_czk(
    declared: Optional[Decimal], balances: Optional[Dict[str, Decimal]]
) -> Decimal:
    """CZK value of the T212 cash that API orders cannot spend.

    A manually declared amount wins over the tracked ledger. With neither, the
    amount is unknown and this raises rather than assume zero — assuming zero is
    what let runs through that T212 then rejected part-way.
    """
    if declared is not None:
        return declared
    if balances is None:
        raise ForeignCashUnknownError(
            "T212 cash held in other currencies is unknown: the ledger has never "
            "been synced and no manual amount is set"
        )
    return value_in_czk(balances)


def stored_non_czk_cash_czk(
    declared: Optional[Decimal], balances: Optional[Dict[str, Decimal]]
) -> Decimal:
    """Like `non_czk_cash_czk`, for interactive callers that cannot run a sync.

    A ledger that has not been synced yet counts as zero here so the app keeps
    working until the first scheduled sync; the scheduled jobs use the strict variant.
    """
    if declared is None and balances is None:
        log.warning("T212 foreign cash ledger not synced yet; assuming none")
        return Decimal("0")
    return non_czk_cash_czk(declared, balances)


if __name__ == "__main__":
    from core.settings import UserSettings

    # Read-only: shows what a sync would store, without storing it.
    _user = UserRecord.get_cron_users()[0]
    _us = UserSettings.from_user(_user)
    _t212 = Trading212(_us.t212_id_key, _us.t212_private_key, env=_us.env)
    _stored = _stored_balances(_user)
    _items, _reached = _t212.transactions_until(
        _user.t212_foreign_cash_cursor if _stored is not None else None
    )
    _base = _stored if _stored is not None and _reached else {}
    _balances = apply_transactions(_base, _items)
    print(f"stored={_stored} new_transactions={len(_items)} reached_cursor={_reached}")
    print(f"balances={_balances} value_czk={value_in_czk(_balances):.2f}")
