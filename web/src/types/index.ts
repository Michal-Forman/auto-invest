export type RunStatus = "CREATED" | "PENDING" | "FINISHED" | "FILLED" | "FAILED" | "CANCELLED";
export type OrderStatus = "SUBMITTED" | "FILLED" | "FAILED" | "CANCELLED";
export type Exchange = "T212" | "Coinmate";
export type CapType = "none" | "soft" | "hard";

export interface Run {
  id: string;
  created_at: string;
  status: RunStatus;
  total_czk: number;
  order_count: number;
}

export interface Order {
  id: string;
  run_id: string;
  ticker: string;
  display_name: string;
  exchange: Exchange;
  czk_amount: number;
  quantity: number | null;
  fill_price: number | null;
  status: OrderStatus;
}

export interface RunDetail extends Run {
  orders: Order[];
}

export interface Instrument {
  ticker: string;
  display_name: string;
  exchange: Exchange;
  cap_type: CapType;
  currency: string;
  instrument_type: string;
  target_weight: number;
  ath_price: number;
  current_price: number;
  drop_pct: number;
  multiplier: number;
  adjusted_weight: number;
  next_czk: number;
}

export interface InstrumentRegistryItem {
  ticker: string;
  display_name: string;
  yahoo_symbol: string;
  currency: string;
  instrument_type: string;
  cap_type: CapType;
}

export interface Config {
  invest_amount: number;
  t212_weight: number;
  btc_weight: number;
  invest_interval: string;
  environment: "dev" | "prod";
  instruments: InstrumentRegistryItem[];
}

export interface PreviewItem {
  ticker: string;
  display_name: string;
  target_weight: number;
  drop_pct: number;
  multiplier: number;
  adjusted_weight: number;
  czk_amount: number;
  note: string;
}

export interface ExchangeFundingItem {
  exchange: string;
  available_czk: number;
  one_time_czk: number;
  dca_reserve_czk: number;
  needed_czk: number;
  shortfall_czk: number;
  is_short: boolean;
  account: string | null;
  vs: string | null;
  suggested_topup_czk: number | null;
  qr_data_uri: string | null;
}

export interface FundingCheckResponse {
  sufficient: boolean;
  exchanges: ExchangeFundingItem[];
}

export interface PendingInvestmentResponse {
  run_id: string;
  amount_czk: number;
  created_at: string;
  expires_at: string;
  funding: FundingCheckResponse;
}

export interface InvestOrPendingResponse {
  placed: boolean;
  invest: { run_id: string; total_czk: number } | null;
  pending: PendingInvestmentResponse | null;
}

export interface AnalyticsRunItem {
  date: string;
  czk: number;
  status: string;
}

export interface AnalyticsAllocationItem {
  date: string;
  [ticker: string]: string | number;
}

export interface AnalyticsStatusItem {
  status: string;
  count: number;
}

export interface PortfolioValueItem {
  date: string;
  value: number;
}

export interface WarningItem {
  ticker: string;
  type: string;
  detail: string;
}

export interface HoldingItem {
  ticker: string;
  value_czk: number;
}

export interface ProfitLossResponse {
  filled_run_count: number;
  total_invested_czk: number;
  current_value_czk: number;
  gain_czk: number;
  gain_pct: number;
}

export interface PortfolioHistoryItem {
  date: string;
  value: number;
}

export interface StrategyComparisonItem {
  date: string;
  actual_value: number;
  baseline_value: number;
}

export interface HoldingRatioItem {
  ticker: string;
  ratio_pct: number;
}

export interface UserProfile {
  t212_id_key: string;
  t212_private_key: string;
  coinmate_client_id: number | null;
  coinmate_public_key: string;
  coinmate_private_key: string;
  pie_id: number | null;
  t212_weight: number | null;
  btc_weight: number | null;
  invest_amount: number | null;
  invest_interval: string | null;
  balance_buffer: number | null;
  balance_alert_days: number | null;
  btc_withdrawal_treshold: number | null;
  btc_external_adress: string;
  t212_deposit_account: string | null;
  t212_deposit_vs: string | null;
  coinmate_deposit_account: string | null;
  coinmate_deposit_vs: string | null;
  cron_enabled: boolean;
  notifications_enabled: boolean;
  btc_withdrawals_enabled: boolean;
  trading212_enabled: boolean;
  coinmate_enabled: boolean;
  t212_non_czk_cash: number | null;
  t212_foreign_cash: Record<string, string> | null;
}
