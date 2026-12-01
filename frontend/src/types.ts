export type Symbol = 'SPY' | 'QQQ' | 'IWM';
export type Settings = {
  symbol: Symbol;
  enabled_symbols: Symbol[];
  entry_preset: 'confirmed_breakout' | 'confirmed_transition' | 'probable_breakout';
  extended_hours: boolean;
  require_alignment: boolean;
  require_session_pivots: boolean;
  lookback: number;
  momentum_bars: number;
  max_premium: number;
  daily_loss_limit: number;
  initial_stop_pct: number;
  exit_buffer_cents: number;
  take_profit_pct: number | null;
  break_even_activation_pct: number | null;
  trailing_activation_pct: number;
  trailing_distance_pct: number;
  max_hold_minutes: number;
  entry_start: string;
  entry_end: string;
  flatten_time: string;
  cooldown_minutes: number;
  max_entries_per_day: number | null;
  max_strike_distance_pct: number;
  max_spread_absolute: number;
  max_spread_pct: number;
  estimated_fee_per_side: number;
  quote_max_age_seconds: number;
};
export type Bar = {symbol: Symbol; timestamp: string; open: number; high: number; low: number; close: number; volume: number};
export type ChartIndicatorPoint = {timestamp: string; vwap: number | null; ema9: number | null;
  ema20: number | null; ema50: number | null};
export type SpotQuote = {symbol: Symbol; price: number; timestamp: string; source: string; quality: string};
export type FormingCandle = {timestamp: string; open: number; high: number; low: number;
  close: number; updated_at: string; observations: number; origin: 'sampled_trades'};
export type Bias = {
  session_vwap_samples: number;
  direction: 'long' | 'short' | 'flat'; conviction: number; trend_level: number;
  momentum_label: string; vwap_label: string; ema_stack: string; ready: boolean;
  strength_ratio: number; ema9: number | null; ema20: number | null;
  ema50: number | null; vwap: number | null;
  regression_span: number | null; structure_direction: 'long' | 'short' | 'flat';
  last_pivot_high: number | null; last_pivot_low: number | null;
  session_structure_direction: 'long' | 'short' | 'flat'; session_pivots_ready: boolean;
};
export type AlertStatus = {
  status: 'disabled' | 'untested' | 'healthy' | 'degraded'; provider: string | null;
  started_at: string | null; last_success_at: string | null; last_failure_at: string | null;
  last_failure_reason: string | null; delivered: number; failed: number; dropped: number;
  queued: number; in_flight: boolean;
};
export type NotificationEvent = {
  id: string; kind: 'entry_fill' | 'exit_fill' | 'daily_halt'; timestamp: string; message: string;
};
export type EntryResearch = {
  at: string; spot_at: string; quote_at: string; contract_symbol: string; kind: 'call' | 'put'; strike: number;
  status: 'estimated' | 'unavailable';
  reason: string | null; model: string; maturity: string | null; spot: number; mid: number;
  delta: number | null; iv: number | null; rate: number; dividend_yield: number; year_basis: string;
};
export type EntryAlignment = {status: 'aligned' | 'conflict' | 'warming_up' | 'no_bias';
  direction: 'long' | 'short' | 'flat'; checks: Record<string, boolean>; reasons: string[]};
export type Trade = {id: string; symbol: string; kind: string; entry_time: string; exit_time: string;
  entry_price: number; exit_price: number; pnl: number; reason: string;
  entry_quote?: {source?: string | null; quality: string; timestamp: string} | null;
  exit_quote?: {source?: string | null; quality: string; timestamp: string} | null};
export type Command = {id: string; kind: string; status: string; result: string | null; created_at: string};
export type ContractSample = {
  symbol: string; strike: number; bid: number | null; ask: number | null;
  bid_size: number | null; ask_size: number | null; quote_age_seconds: number | null;
  premium: number | null; spread_absolute: number | null; spread_pct: number | null;
  planned_loss: number | null; rejection_reasons: string[];
};
export type ContractEvaluation = {
  schema_version: number; universe_count: number; eligible_count: number; fresh_executable_count: number;
  accepted_count: number; rejected_count: number; rejection_counts: Record<string, number>;
  metadata_exclusion_counts: Record<string, number>; selected_symbol: string | null;
  cheapest_executable: ContractSample | null; tightest_spread_within_budget: ContractSample | null;
  examples: ContractSample[]; spot: number; thresholds: {
    max_premium: number; max_spread_absolute: number; max_spread_pct: number; max_strike_distance_pct: number;
    quote_max_age_seconds: number; estimated_fee_per_side: number; initial_stop_pct: number;
    exit_buffer_cents: number; available_cash: number; remaining_loss_budget: number;
  };
};
export type DecisionPayload = {
  stage: string; attempt_id: string; symbol: Symbol; direction: string; candle_time: string;
  evaluated_at: string; config_version: number; provider: string; feed_quality: string;
  outcome: string; reason?: string; contract_symbol?: string | null; summary?: ContractEvaluation;
};
export type ActivityEvent = {id: number; kind: string; created_at: string; payload: unknown};
export type EvaluationTotals = {
  attempts: number; selected: number; rejected: number; eligible: number; rejected_contracts: number;
  rejection_counts: Record<string, number>; entry_decisions: Record<string, number>;
};
export type Report = {
  mode: string; valid_options_pnl: boolean; source: string; signals: number; trade_count: number;
  pnl: number | null; return_pct: number | null; max_drawdown: number | null;
  win_rate: number | null; expectancy: number | null; note: string;
  coverage: {bars: number; quotes: number; gaps: number; open_exposure: boolean};
  trades: Trade[]; error?: string;
  alignment_blocks?: number;
  contract_evaluations?: EvaluationTotals;
};
export type Job = {id: string; dataset: string; status: string; result: Report | {error: string} | null;
  created_at: string};
export type ShadowMetrics = {
  net_pnl: number | null; max_drawdown: number | null; payoff_ratio: number | null;
  win_rate: number | null; average_hold_seconds: number | null; average_peak_giveback: number | null;
  skipped_opportunities: number; busy_qualifying_bars: number; trades: number;
};
export type ShadowPair = Partial<Record<'5' | '8', ShadowMetrics>>;
export type ShadowSession = {
  date: string; phase: 'initial' | 'heldout'; status: 'scheduled' | 'active' | 'valid' | 'incomplete';
  reasons: string[]; variants: ShadowPair;
  coverage?: {expected_per_symbol: number; timely_candles: Record<string, number>};
};
export type ShadowProtocol = {
  id: string; created_at: string; starting_equity: number; baseline: Settings;
  session_dates: string[]; latency_ms: number; slippage: number; ranking_window_seconds: number;
};
export type ImplementationAmendment = {
  kind: string; effective_at?: string; approved_at: string;
  ranking_window_seconds_before?: number; ranking_window_seconds_after?: number; source_commit?: string;
  prior_amendment?: ImplementationAmendment;
};
export type ShadowSnapshot = {
  enabled: boolean; status: string; stale?: boolean; heartbeat?: string | null; protocol?: ShadowProtocol | null;
  sessions_closed?: number; valid_pairs?: number; variants?: ShadowPair; sessions?: ShadowSession[];
  current_session?: ShadowSession | null;
  observed_at?: string | null; last_sequence?: number; capture_healthy?: boolean; replaying?: boolean;
  capture?: {updated_at: string; queued: number; dropped: number; failed: number; storage_full: boolean; closed: boolean} | null;
  effective_ranking_window_seconds?: number;
  implementation_amendment?: ImplementationAmendment | null;
  heldout?: {valid_pairs: number; required_pairs: number; mean_paired_net_pnl: number | null;
    no_worse_max_drawdown: boolean | null};
};
export type Snapshot = {
  backup_feed_status?: 'unknown' | 'healthy' | 'degraded' | 'disabled';
  backup_feed_error?: string | null;
  backup_feed_checked_at?: string | null;
  operational_events?: ActivityEvent[];
  shadow_experiment: ShadowSnapshot;
  markets: Record<Symbol, MarketSnapshot>;
  server_time: string; alert_status: AlertStatus; notification_events: NotificationEvent[];
  entry_research: EntryResearch | null;
  activity_events: ActivityEvent[];
  entry_diagnostics_health: {queued: number; failed: number; dropped: number};
  mode: 'PAPER'; paused: boolean; pause_reason: string; halted_date: string | null;
  equity: number; realized: number; day_pnl: number; unrealized: number; entries_today: number;
  settings: Settings; pending_settings: Settings | null; config_version: number;
  settings_revision: number;
  position_quote_age_seconds: number | null; position_quote_stale: boolean;
  provider: string; feed_quality: string; connected: boolean; reconciled: boolean;
  error: string | null; skip_reason: string; heartbeat: string | null; engine_stale: boolean;
  live_quote: SpotQuote | null; forming_candle: FormingCandle | null;
  live_quote_fresh: boolean; live_quote_age_seconds: number | null; live_quote_error: string | null;
  last_bar: Bar | null; bars: Bar[]; indicator_points: ChartIndicatorPoint[]; bias: Bias; commands: Command[];
  entry_alignment: EntryAlignment; market_bar_age_seconds: number | null; market_bar_stale: boolean;
  trades: {payload: Trade}[]; jobs: Job[]; backtest_allowed: boolean; backtest_reason: string;
  position: null | {contract: {symbol: string; underlying: Symbol; kind: string; strike: number; expiration: string};
    entry_price: number; entry_spot: number | null; entry_time: string; trailing_active: boolean;
    break_even_active: boolean; high_bid: number;
    last_bid: number | null; settings: Settings; config_version: number};
  order: null | {client_id?: string; symbol: string; side: string; status: string; limit_price: number};
};

export type MarketSnapshot = Pick<Snapshot,
  'last_bar' | 'bars' | 'indicator_points' | 'bias' | 'live_quote' | 'forming_candle' | 'live_quote_error' |
  'live_quote_fresh' | 'live_quote_age_seconds' | 'entry_alignment' |
  'market_bar_age_seconds' | 'market_bar_stale' | 'skip_reason' | 'entry_research'> & {
    symbol: Symbol; market_connected: boolean; market_error: string | null;
  };
