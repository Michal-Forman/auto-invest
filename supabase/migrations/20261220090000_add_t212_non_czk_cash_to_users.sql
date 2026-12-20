-- Cash a user holds on Trading 212 in currencies other than CZK, valued in CZK.
-- T212 reports one combined availableToTrade figure, but API orders can only spend
-- the primary-currency (CZK) part, so the funding gate subtracts this amount.
-- Nullable with no default: the application treats NULL as 0.
ALTER TABLE public.users
  ADD COLUMN t212_non_czk_cash numeric;
