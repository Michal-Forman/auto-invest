-- Ledger of the cash a user holds on Trading 212 in currencies other than CZK, e.g.
-- {"HUF": "17148.91", "USD": "49.26"}. The T212 API reports one combined
-- availableToTrade figure and no per-currency split, but API orders can only spend
-- CZK, so the funding gate subtracts this cash. core.foreign_cash derives it by
-- summing the non-CZK entries of the account's transaction history and keeps it
-- current incrementally; the cursor is the `reference` of the newest transaction
-- already counted. Nullable with no default: NULL means "never synced".
-- users.t212_non_czk_cash stays as an optional manual override of the derived value.
ALTER TABLE public.users
  ADD COLUMN t212_foreign_cash jsonb,
  ADD COLUMN t212_foreign_cash_cursor text;
