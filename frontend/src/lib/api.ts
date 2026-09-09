/**
 * API client for the Wallet Autopilot backend.
 *
 * Every function here hits the real backend. If the backend is down or an
 * endpoint fails, the error propagates so the UI can show it — the UI must
 * never silently fall back to fabricated data (spec §93, §114).
 */

/**
 * Where the browser sends API calls: THIS origin, never the backend.
 *
 * Requests go to `/api/...` on the Next server, which proxies them to
 * the backend in `src/app/api/[...path]/route.ts` and attaches the
 * `EXECUTION_API_TOKEN` bearer credential on the way.
 *
 * IT MUST STAY EMPTY. The backend guards every route that can move
 * money or mint a signing key behind that token, and the token cannot
 * be sent from here: Next inlines every `NEXT_PUBLIC_*` value into the
 * JavaScript bundle at build time, so a token placed in one is readable
 * by anyone who loads the page. Pointing this at the backend directly
 * would restore the defect this replaced — the dashboard calling
 * guarded endpoints with no credential and getting 401 on every write,
 * including the trading-mode switch.
 *
 * The backend origin is now configured SERVER-side as `BACKEND_ORIGIN`
 * (see `frontend/.env.example`), which also means the API no longer
 * needs to be reachable from the browser at all.
 */
export const API_BASE = "";

/** Human-readable target for error messages, where "" reads badly. */
const API_LABEL = "the dashboard's /api proxy";

/**
 * How a request failed. The distinction is the point: before this, every
 * network-level rejection — a stopped backend, a CORS refusal, a DNS
 * failure — produced the identical message "Cannot reach the backend",
 * so a backend that was running, healthy, and returning HTTP 500 was
 * reported to the user as a stopped process.
 */
export type ApiFailureKind =
  | "NETWORK" // nothing answered: wrong port, process down, DNS
  // Retained for the dashboard's diagnostics table, but no longer
  // reachable: every call is same-origin through the /api proxy, and a
  // same-origin request cannot fail the CORS access check.
  | "BLOCKED"
  | "HTTP" // the backend answered with 4xx/5xx
  | "PARSE"; // answered, but the body was not the JSON we expect

export class ApiError extends Error {
  status: number;
  kind: ApiFailureKind;
  /** Set when the backend identified itself as the error's source. */
  backendReached: boolean;
  url: string;

  constructor(
    message: string,
    status: number,
    kind: ApiFailureKind = "HTTP",
    opts?: { backendReached?: boolean; url?: string }
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.kind = kind;
    this.backendReached = opts?.backendReached ?? status > 0;
    this.url = opts?.url ?? "";
  }
}

async function fetchAPI<T>(path: string, options?: RequestInit): Promise<T> {
  const url = `${API_BASE}${path}`;
  let res: Response;

  try {
    res = await fetch(url, {
      ...options,
      headers: { "Content-Type": "application/json", ...options?.headers },
    });
  } catch {
    // A bare TypeError: the browser would not give us a response.
    //
    // This used to need a `no-cors` probe to tell a CORS refusal from an
    // unreachable host, because both surface as an identical TypeError.
    // That ambiguity is gone: every call is now same-origin to this
    // Next server's own /api proxy, and a same-origin request cannot
    // fail the CORS access check. So the only remaining cause is that
    // the page's own server is not answering.
    //
    // A backend that is down no longer lands here at all — the proxy
    // answers 502 with a `detail`, which falls through to the HTTP
    // branch below and says so precisely.
    throw new ApiError(
      `No response from ${API_LABEL} at ${window.location.origin}. The ` +
        `dashboard server itself is not answering — if it is still ` +
        `starting, retry in a moment.`,
      0,
      "NETWORK",
      { backendReached: false, url }
    );
  }

  if (!res.ok) {
    // The backend answered. Whatever is wrong, it is not reachability,
    // and the message must not suggest otherwise.
    const body = await res.json().catch(() => null);
    const detail =
      (body && (body.detail as string)) ||
      `${res.status} ${res.statusText || "error"}`;
    throw new ApiError(
      `Backend returned HTTP ${res.status}: ${detail}`,
      res.status,
      "HTTP",
      {
        backendReached: true,
        url,
      }
    );
  }

  try {
    return (await res.json()) as T;
  } catch {
    throw new ApiError(
      `Backend returned HTTP ${res.status} but the body was not valid JSON.`,
      res.status,
      "PARSE",
      { backendReached: true, url }
    );
  }
}

/** SWR fetcher. */
export const fetcher = <T,>(path: string) => fetchAPI<T>(path);

// ── Health ──────────────────────────────────────────────────────────

export interface ComponentHealth {
  status: string;
  detail?: string | null;
  latency_ms?: number | null;
}

export interface DetailedHealth {
  status: string;
  components: Record<string, ComponentHealth>;
  config: Record<string, unknown>;
}

export const getDetailedHealth = () =>
  fetchAPI<DetailedHealth>("/api/health/detailed");

// ── Trading runtime state ───────────────────────────────────────────

export interface TradingState {
  mode: "OFF" | "PAPER" | "SHADOW" | "LIVE";
  is_paused: boolean;
  emergency_stop: boolean;
  emergency_stopped_at: string | null;
  emergency_stop_reason: string | null;
  can_open_new_trades: boolean;
  blocking_reasons: string[];
  previous_mode: string | null;
  last_mode_change_at: string | null;
}

export const getTradingState = () =>
  fetchAPI<TradingState>("/api/trading/mode");

export const setTradingMode = (mode: string, confirm = false) =>
  fetchAPI<TradingState>("/api/trading/mode", {
    method: "POST",
    body: JSON.stringify({ mode, confirm }),
  });

export const pauseTrading = () =>
  fetchAPI<TradingState>("/api/trading/pause", { method: "POST" });

export const resumeTrading = () =>
  fetchAPI<TradingState>("/api/trading/resume", { method: "POST" });

export interface EmergencyStopResult {
  status: string;
  new_entries: string;
  state: TradingState;
  pending_intents_cancelled: number;
  open_positions: number;
  close_positions: {
    requested: boolean;
    status: string;
    positions_still_open?: number;
    message: string;
  } | null;
  message: string;
}

export const emergencyStop = (closePositions = false, reason?: string) =>
  fetchAPI<EmergencyStopResult>("/api/trading/emergency-stop", {
    method: "POST",
    body: JSON.stringify({ close_positions: closePositions, reason }),
  });

export const clearEmergencyStop = () =>
  fetchAPI<TradingState>("/api/trading/emergency-stop/clear", {
    method: "POST",
  });

export const cancelPending = () =>
  fetchAPI<{ status: string; cancelled: number; message: string }>(
    "/api/trading/cancel-pending",
    { method: "POST" }
  );

// ── Portfolio ───────────────────────────────────────────────────────

export interface PortfolioOverview {
  // ── SOL is the real currency of this API ──────────────────────────
  //
  // The USD fields below are permanently null by design and say so in
  // `equity_unavailable_reason`. These SOL fields carry the actual
  // figures and belong to the ledger named in `ledger`.
  ledger: string;
  realized_pnl_sol: number | null;
  unrealized_pnl_sol: number | null;
  total_pnl_sol: number | null;
  invested_sol: number | null;
  portfolio_value_sol: number | null;
  win_rate: number | null;
  unmarked_positions: number | null;
  pnl_notes: string[];

  total_equity_usd: number | null;
  daily_pnl_usd: number | null;
  total_pnl_usd: number | null;
  drawdown_pct: number | null;
  exposure_pct: number | null;
  equity_available: boolean;
  equity_unavailable_reason: string;
  /** Positions in the ledger currently in force — see `open_positions_ledger`. */
  open_positions: number;
  open_positions_ledger: string;
  paper_open_positions: number;
  live_open_positions: number;
  today_signals: number;
  today_trades: number;
  today_copies: number;
  today_skips: number;
  tracked_wallets: number;
  /** Soft-delete flag count. Not the same as being monitored. */
  active_wallets: number;
  /** Wallets the listener is actually subscribed to. */
  monitoring_wallets: number;
  risk_events_today: number;
  system_status: string;
  trading_mode: string;
  is_paused: boolean;
  emergency_stop: boolean;
}

export const getPortfolioOverview = () =>
  fetchAPI<PortfolioOverview>("/api/portfolio/overview");

export interface RiskOverview {
  /** Null when exposure cannot be computed — never a fabricated zero. */
  total_exposure_pct: number | null;
  max_position_pct: number | null;
  daily_loss_pct: number | null;
  positions_at_risk: number | null;
  exposure_available: boolean;
  unavailable_reason: string | null;
  risk_events_today: number;
  limits: Record<string, number>;
}

export const getRiskOverview = () =>
  fetchAPI<RiskOverview>("/api/portfolio/risk");

// ── Wallets ─────────────────────────────────────────────────────────

/** The six independent wallet states (G1 §5). */
export interface WalletStates {
  tracking: string;
  ingestion: string;
  analysis: string;
  monitoring: string;
  data_quality: string;
  provenance: string;
  total_transactions: number | null;
  settled_trades: number | null;
  last_ingestion_at: string | null;
  last_error: string | null;
  counts_as_evidence: boolean;
}

export interface TrackedWallet {
  id: string;
  address: string;
  label: string | null;
  status: string;
  is_active: boolean;
  history_ingested: boolean;
  total_transactions: number;
  /**
   * These describe the SOURCE wallet's own trading history — not our
   * paper or backtest performance. The names say so deliberately.
   */
  source_skill_score: number | null;
  source_win_rate: number | null;
  source_pnl_sol: number | null;
  states: WalletStates;
  created_at: string;
}

export interface WalletListCounts {
  returned: number;
  real_wallets: number;
  non_evidence_wallets: number;
  qualified_wallets: number;
  tiers: Record<string, number>;
}

export const getTrackedWallets = (includeRemoved = false) =>
  fetchAPI<{
    wallets: TrackedWallet[];
    total: number;
    counts: WalletListCounts;
    note: string | null;
  }>(`/api/wallets${includeRemoved ? "?include_removed=true" : ""}`);

export interface RemovalResult {
  message: string;
  operation: string;
  ok: boolean;
  address: string;
  steps: { step: string; status: string; detail: string }[];
  warnings: string[];
  retained_records: Record<string, number> | null;
  deleted_records: Record<string, number> | null;
}

export const getNonEvidenceWallets = () =>
  fetchAPI<{ wallets: any[]; total: number; note: string }>(
    "/api/wallets/maintenance/non-evidence"
  );

export const getOrphanedWallets = () =>
  fetchAPI<{ wallets: any[]; total: number; note: string }>(
    "/api/wallets/maintenance/orphans"
  );

export const removeOrphanWallet = (walletId: string, purge = false) =>
  fetchAPI<RemovalResult>(
    `/api/wallets/maintenance/orphans/${walletId}?purge=${purge}`,
    { method: "DELETE" }
  );

export const removeAllNonEvidenceWallets = (purge = false) =>
  fetchAPI<{ processed: number; succeeded: number; failed: number }>(
    `/api/wallets/maintenance/non-evidence/remove?purge=${purge}`,
    { method: "POST" }
  );

/** Add a wallet to track.
 *
 * `monitorImmediately` decides WHEN the listener starts watching for new
 * trades, not whether it ever does. Left false, the wallet is created
 * INGESTING, the historical backfill runs, and the backend promotes it
 * to MONITORING when that finishes — so it gets watched either way. Set
 * true, it is MONITORING from creation and history loads in parallel.
 */
export const addTrackedWallet = (
  address: string,
  label?: string,
  monitorImmediately = false
) =>
  fetchAPI<TrackedWallet>("/api/wallets", {
    method: "POST",
    body: JSON.stringify({
      address,
      label: label || null,
      monitor_immediately: monitorImmediately,
    }),
  });

/** What a tracked wallet holds — chain truth and our reconstruction. */
export interface WalletChainHoldings {
  address: string;
  sol_balance: number | null;
  /** null when the chain read failed — not zero, which would mean empty. */
  token_count: number | null;
  tokens: {
    mint: string;
    amount: number;
    decimals: number;
    /** null when the token is unnamed or its symbol was unrenderable. */
    symbol: string | null;
    /** https URL to the token image, or null. Third-party host. */
    icon: string | null;
  }[];
  fetched_at: string | null;
  error: string | null;
}

export interface WalletOpenPosition {
  token_address: string;
  token_symbol: string | null;
  token_icon: string | null;
  entry_time: string | null;
  entry_price_sol: number | null;
  entry_amount: number | null;
  entry_value_sol: number | null;
  market_cap_at_entry: number | null;
  /** null when the chain could not be read. */
  still_held_on_chain: boolean | null;
}

export interface WalletClosedTrade {
  token_address: string;
  token_symbol: string | null;
  token_icon: string | null;
  entry_time: string | null;
  exit_time: string | null;
  entry_value_sol: number | null;
  exit_value_sol: number | null;
  realized_pnl_sol: number | null;
  return_pct: number | null;
  hold_duration_seconds: number | null;
}

export interface WalletHoldings {
  wallet_id: string;
  address: string;
  status: string;
  chain: WalletChainHoldings;
  open_positions: WalletOpenPosition[];
  open_count: number;
  recent_closed: WalletClosedTrade[];
  closed_total: number;
}

export const getWalletHoldings = (walletId: string) =>
  fetchAPI<WalletHoldings>(`/api/wallets/${walletId}/holdings`);

export const getWalletDetail = (walletId: string) =>
  fetchAPI<{
    wallet: TrackedWallet;
    metrics: Record<string, unknown> | null;
    profile: Record<string, unknown> | null;
    recent_trades: Record<string, unknown>[];
  }>(`/api/wallets/${walletId}`);

export const updateWalletStatus = (walletId: string, status: string) =>
  fetchAPI<{ message: string }>(`/api/wallets/${walletId}/status`, {
    method: "PATCH",
    body: JSON.stringify({ status }),
  });

/**
 * Remove a wallet. `purge=false` (the default) stops tracking but KEEPS
 * historical trades and research data; `purge=true` irreversibly deletes
 * the wallet and every record referencing it.
 */
export const removeWallet = (walletId: string, purge = false) =>
  fetchAPI<RemovalResult>(
    `/api/wallets/${walletId}?purge=${purge}`,
    { method: "DELETE" }
  );

export const triggerIngestion = (walletId: string) =>
  fetchAPI<{ message: string; wallet_id: string }>(
    `/api/wallets/${walletId}/ingest`,
    { method: "POST" }
  );

// ── Positions / history / decisions ─────────────────────────────────

export const getOpenPositions = () =>
  fetchAPI<{ positions: Record<string, unknown>[]; total: number }>(
    "/api/trading/positions"
  );

export const getTradeHistory = (limit = 50) =>
  fetchAPI<{ trades: Record<string, unknown>[]; total: number }>(
    `/api/trading/history?limit=${limit}`
  );

export interface DecisionRow {
  id: string;
  wallet_address: string;
  token_address: string;
  token_symbol: string | null;
  token_icon: string | null;
  side: string;
  outcome: string;
  copy_score: number | null;
  entry_deviation_pct: number | null;
  reasons: string[] | null;
  risk_verdict: string | null;
  risk_reasons: string[] | null;
  created_at: string | null;

  /** When the trade happened ON CHAIN. The authoritative time. */
  block_time: string | null;
  /** When we observed it. Usually seconds after `block_time`. */
  detected_at: string | null;
  detection_latency_ms: number | null;
  transaction_signature: string | null;
  source_entry_price_sol: number | null;
  source_quantity: number | null;
  source_value_usd: number | null;
  market_cap_usd: number | null;
  liquidity_usd: number | null;
  approved_notional_sol: number | null;
  binding_constraint: string | null;
  /** One sentence explaining why this outcome, threshold included. */
  deciding_reason: string | null;
}

export interface DecisionsResponse {
  decisions: DecisionRow[];
  total: number;
  min_copy_score: number;
  score_bands: { copy: string; watch: string; skip: string };
}

export const getRecentDecisions = (limit = 50) =>
  fetchAPI<DecisionsResponse>(`/api/trading/decisions?limit=${limit}`);

// ── Backtests ───────────────────────────────────────────────────────

export interface BacktestRow {
  id: string;
  name: string | null;
  status: string;
  copy_mode: string;
  wallet_addresses: string[];
  initial_capital_usd: number;
  date_range_start: string | null;
  date_range_end: string | null;
  created_at: string | null;
}

export interface BacktestConfigInput {
  wallet_addresses: string[];
  date_range_start: string;
  date_range_end: string;
  // Units are explicit — supply SOL, or USD with a rate (§19).
  initial_capital_sol?: number;
  initial_capital_usd?: number;
  sol_usd_rate?: number;
  copy_mode?: string;
  latency_seconds?: number;
  slippage_bps?: number;
  fee_bps?: number;
  name?: string;
}

export const createBacktest = (config: BacktestConfigInput) =>
  fetchAPI<{ id: string; status: string; message?: string }>("/api/backtests", {
    method: "POST",
    body: JSON.stringify(config),
  });

export interface BacktestMetrics {
  total_return_pct: number | null;
  net_pnl: number | null;
  win_rate: number | null;
  total_source_trades: number | null;
  copied_trades: number | null;
  skipped_trades: number | null;
  max_drawdown_pct: number | null;
  profit_factor: number | null;
  expectancy: number | null;
  avg_entry_deviation_pct: number | null;
  avg_execution_drag_pct: number | null;
  final_capital_sol: number | null;
  avg_slippage_bps: number | null;
  avg_detection_latency_ms: number | null;
  failed_trade_rate: number | null;
}

export interface BacktestResult {
  id: string;
  name: string | null;
  status: "queued" | "running" | "completed" | "failed";
  metrics: BacktestMetrics | null;
  error: string | null;
  progress?: {
    stage: string | null;
    progress_pct: number | null;
    processed_trades: number | null;
    total_trades: number | null;
  };
  data_quality_score?: number | null;
  data_quality_details?: Record<string, unknown>;
  initial_capital_sol?: number | null;
  initial_capital_usd?: number | null;
  sol_usd_rate?: number | null;
  equity_curve_points?: { timestamp: string; equity_sol: number; drawdown_pct: number }[];
  config?: Record<string, unknown>;
  created_at: string | null;
}

export const getBacktestResult = (id: string) =>
  fetchAPI<BacktestResult>(`/api/backtests/${id}`);

export interface StrategyComparison {
  return_pct: number | null;
  final_capital_sol: number | null;
  trades: number | null;
  copied: number | null;
  skipped: number | null;
  settled: number | null;
  unsettled: number | null;
  missing_data: number | null;
  cohort_return_pct: number | null;
  cohort_win_rate: number | null;
  cohort_max_drawdown_pct: number | null;
  is_theoretical_bound: boolean;
}

export interface BacktestComparison {
  backtest_id: string;
  status: string;
  strategies: Record<string, StrategyComparison> | null;
  common_cohort_size?: number | null;
  cohort_limitation?: string | null;
  skip_analysis?: Record<string, Record<string, unknown>> | null;
  interpretation?: string | null;
  headline_warning?: string | null;
  message?: string;
}

export const getBacktestComparison = (id: string) =>
  fetchAPI<BacktestComparison>(`/api/backtests/${id}/comparison`);

export interface BacktestTradeRow {
  id: string;
  token_address: string;
  token_symbol: string | null;
  source_entry_price: number | null;
  source_exit_price: number | null;
  simulated_entry_price: number | null;
  simulated_exit_price: number | null;
  source_return_pct: number | null;
  simulated_return_pct: number | null;
  decision: string;
  source_entry_time: string | null;
}

export const getBacktestTrades = (id: string, limit = 100, offset = 0) =>
  fetchAPI<{ trades: BacktestTradeRow[]; total: number }>(
    `/api/backtests/${id}/trades?limit=${limit}&offset=${offset}`
  );

export const getBacktests = () =>
  fetchAPI<{ backtests: BacktestRow[]; total: number }>("/api/backtests");

// ── Live Activity (Phase 1 / ISSUE-04) ──────────────────────────────

export interface ActivityEvent {
  event_id: string;
  timestamp: string | null;
  block_time: string | null;
  wallet: string;
  signature: string;
  token: string;
  token_symbol: string | null;
  side: string;
  source_price_sol: number | null;
  source_quantity: number | null;
  entry_deviation_pct: number | null;
  value_sol: number | null;
  dex: string | null;
  wallet_score: number | null;
  copy_score: number | null;
  confidence: number | null;
  decision: string | null;
  decision_reasons: string[] | null;
  risk_verdict: string | null;
  risk_reasons: string[] | null;
  risk_event_id: string | null;
  /**
   * WHY the copy was the size it was — present on SKIPs too, which is
   * the point: it separates "this wallet did not earn exposure" from
   * "we could not fund it". null means the decision predates the sizing
   * record or evaluation stopped before sizing ran — never that the
   * size was zero.
   */
  sizing: {
    source_value_sol: number | null;
    available_capital_sol: number | null;
    requested_notional_sol: number | null;
    approved_notional_sol: number | null;
    binding_constraint: string | null;
    method: string | null;
    liquidity_quality: string | null;
    detail: Record<string, unknown> | null;
  } | null;
  trade_intent: { id: string; state: string; amount_sol: number | null } | null;
  paper_execution: {
    order_id: string;
    side: string;
    fill_price_sol: number | null;
    observed_price_sol: number | null;
    quantity: number | null;
    notional_sol: number | null;
    fees_sol: number | null;
    price_quality: string | null;
  } | null;
  position: {
    id: string;
    is_open: boolean;
    entry_price_sol: number | null;
    exit_price_sol: number | null;
    realized_pnl_sol: number | null;
    return_pct: number | null;
    exit_reason: string | null;
    unrealized_pnl_sol: number | null;
    mark_quality: string;
  } | null;
  /**
   * MY REAL TRADE. Deliberately a separate field from
   * `paper_execution`: one spent simulated money and one spent real
   * money, and a UI that showed a single field for both would make
   * confusing them inevitable.
   */
  live_execution: {
    position_id: string;
    is_open: boolean;
    state: string;
    entry_signature: string | null;
    exit_signature: string | null;
    quantity: number | null;
    entry_price_sol: number | null;
    notional_sol: number | null;
    fees_sol: number | null;
    realized_pnl_sol: number | null;
    /** UNKNOWN, never 0, when there is no reliable mark. */
    unrealized_pnl_sol: number | null;
    mark_price_sol: number | null;
    mark_quality: string;
    return_pct: number | null;
    exit_reason: string | null;
    network: string | null;
    route: string | null;
    error: string | null;
  } | null;
  detection_latency_ms: number | null;
  decision_latency_ms: number | null;
  // Explicit spot semantics — a SELL is a mirror exit, never a short.
  source_event: "SOURCE_BUY" | "SOURCE_SELL";
  action: "COPY_ENTRY" | "MIRROR_EXIT" | "NO_ACTION";
  action_label: string;
  exit_reason: string | null;
  position_closed: boolean | null;
  is_short: boolean;
  status: string;
}

export interface ActivityResponse {
  events: ActivityEvent[];
  total_returned: number;
  next_cursor: string | null;
  status: "OK" | "NO_DATA";
  message?: string;
}

export const getActivity = (limit = 100, filters?: {
  wallet?: string;
  decision?: string;
  side?: string;
}) => {
  const p = new URLSearchParams({ limit: String(limit) });
  if (filters?.wallet) p.set("wallet", filters.wallet);
  if (filters?.decision) p.set("decision", filters.decision);
  if (filters?.side) p.set("side", filters.side);
  return fetchAPI<ActivityResponse>(`/api/activity?${p.toString()}`);
};

export interface ActivitySummary {
  signals_total: number;
  signals_today: number;
  decisions_total: number;
  paper_orders_total: number;
  open_positions: number;
  status: "OK" | "NO_DATA";
}

export const getActivitySummary = () =>
  fetchAPI<ActivitySummary>("/api/activity/summary");

// ── Analytics (Phase D) ─────────────────────────────────────────────

export interface Unavailable {
  data_available: false;
  unavailable_reason: string;
}
export type Maybe<T> = (T & { data_available: true }) | Unavailable;

export interface PerfBlock {
  data_available: true;
  source: string;
  backtest_id?: string;
  engine?: string | null;
  initial_capital_sol: number | null;
  final_capital_sol?: number | null;
  equity_sol?: number | null;
  realized_pnl_sol: number | null;
  unrealized_pnl_sol: number | null;
  unrealized_available: boolean;
  unrealized_note: string | null;
  return_pct: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  expectancy_pct: number | null;
  max_drawdown_pct: number | null;
  total_fees_sol: number | null;
  closed_trades?: number | null;
  open_trades?: number | null;
  funded_positions?: number | null;
  copied_trades?: number | null;
  skipped_trades?: number | null;
  total_source_trades?: number | null;
  avg_slippage_bps?: number | null;
  avg_execution_drag_pct?: number | null;
  data_quality_score?: number | null;
  equity_curve?: { timestamp: string; equity_sol: number; drawdown_pct: number }[];
  sample_warning?: string | null;
}

export const getAnalyticsOverview = () =>
  fetchAPI<{ paper: Maybe<PerfBlock>; backtest: Maybe<PerfBlock>; generated_at: string }>(
    "/api/analytics/overview"
  );

export interface AttributionStep {
  step: string;
  label: string;
  return_pct: number | null;
  pnl_sol: number | null;
  note: string;
  is_theoretical: boolean;
}
export const getAnalyticsAttribution = () =>
  fetchAPI<Maybe<{
    steps: AttributionStep[];
    final_executable_return_pct: number | null;
    engine: string | null;
    methodology: string;
    scenarios: Record<string, { return_pct: number | null; fees_sol: number | null }>;
  }>>("/api/analytics/attribution");

export const getAnalyticsFilter = () =>
  fetchAPI<Maybe<{
    verdict: "FILTER_HELPED" | "FILTER_HURT" | "NEUTRAL" | "UNKNOWN";
    benefit_pct: number | null;
    comparison: Record<string, Record<string, number | null>>;
    skip_value: Record<string, unknown> | null;
    identical_rules_note: string;
    warning: string;
  }>>("/api/analytics/filter");

export const getAnalyticsTail = () =>
  fetchAPI<Maybe<{
    settled_trades: number;
    largest_winner_sol: number;
    largest_loser_sol: number;
    mean_return_pct: number | null;
    median_return_pct: number | null;
    top_1pct_contribution: number | null;
    top_5pct_contribution: number | null;
    top_10pct_contribution: number | null;
    concentration_note: string;
    sample_warning: string | null;
  }>>("/api/analytics/tail");

export const getAnalyticsDecisions = () =>
  fetchAPI<Maybe<{
    total_decisions: number;
    by_decision: Record<string, {
      count: number; percentage: number | null; settled_trades: number;
      realized_pnl_sol: number | null; avg_return_pct: number | null;
      win_rate: number | null; note: string | null;
    }>;
  }>>("/api/analytics/decisions");

export const getAnalyticsLatency = () =>
  fetchAPI<{
    data_available: boolean;
    stages: {
      stage: string; observations: number; p50: number | null; p95: number | null;
      p99: number | null; mean: number | null; max: number | null;
      data_available: boolean; unavailable_reason?: string;
    }[];
    note: string;
  }>("/api/analytics/latency");

export const getAnalyticsWallets = () =>
  fetchAPI<Maybe<{ wallets: Record<string, unknown>[]; count: number }>>(
    "/api/analytics/wallets"
  );

// ── Scientific validation (Phase E) ─────────────────────────────────
// Walk-forward out-of-sample validation with purge, embargo and wallet
// holdout. Every field here can be null: an inadequate sample returns
// INSUFFICIENT_SAMPLE rather than a made-up number.

export interface ValidationSummary {
  id: string;
  name: string;
  created_at?: string | null;
  /** The list endpoint returns the verdict as a plain string. */
  verdict?: string | null;
  conclusion?: string | null;
  strategy_version?: string | null;
}

export const getValidations = () =>
  fetchAPI<{ experiments: ValidationSummary[]; total: number }>(
    "/api/validation"
  );

export const getValidation = (id: string) =>
  fetchAPI<any>(`/api/validation/${id}`);

export const getValidationFolds = (id: string) =>
  fetchAPI<any>(`/api/validation/${id}/folds`);

export const getValidationTails = (id: string) =>
  fetchAPI<any>(`/api/validation/${id}/tails`);

export const getValidationComparison = (id: string) =>
  fetchAPI<any>(`/api/validation/${id}/comparison`);

export const runWalkForward = (body: Record<string, unknown>) =>
  fetchAPI<any>("/api/validation/walk-forward", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const getValidationHoldout = (id: string) =>
  fetchAPI<any>(`/api/validation/${id}/holdout`);

// ── Phase F tail research ───────────────────────────────────────────
export const getResearchRuns = () =>
  fetchAPI<{ experiments: any[]; total: number }>("/api/research");

export const getResearchRun = (id: string) =>
  fetchAPI<any>(`/api/research/${id}`);

export const getResearchFeatures = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/features`);

export const getResearchTails = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/tails`);

export const getResearchFilterFailures = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/filter-failures`);

export const getResearchArchetypes = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/wallet-archetypes`);

export const getResearchModels = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/models`);

export const getResearchReport = (id: string) =>
  fetchAPI<any>(`/api/research/${id}/report`);

export const runResearch = (body: Record<string, unknown>) =>
  fetchAPI<any>("/api/research/run", {
    method: "POST",
    body: JSON.stringify(body),
  });

// ── Research population (G2) ────────────────────────────────────────
export interface EligibilityDecision {
  wallet_id: string;
  wallet_address: string;
  eligible: boolean;
  status: string;
  reason: string | null;
  reasons: string[];
  settled_trade_count: number | null;
  open_trade_count: number | null;
  unresolved_trade_count: number | null;
  raw_transaction_count: number | null;
  data_quality: string;
  history_start: string | null;
  history_end: string | null;
  ingestion_status: string;
  reconstruction_status: string;
  provenance: string;
  checks: { check: string; passed: boolean; observed: unknown; requirement: string }[];
}

export const getResearchPopulation = () =>
  fetchAPI<{
    wallets: EligibilityDecision[];
    summary: Record<string, any>;
    note: string;
  }>("/api/research/population");

// ── Execution wallet (Phantom identity + delegated signer) ──────────
//
// Three separate facts, kept separate all the way to the UI:
//
//   identity   a Phantom wallet, proven by signature. Funds the signer.
//              CANNOT sign a trade — Solana has no standing spend
//              approval, so a browser wallet cannot authorise a swap
//              while the user is away.
//   signer     a backend-held keypair. The only thing that can trade
//              unattended, and it holds only what the user sends it.
//   network    whether real execution is permitted here at all.
//
// Collapsing these into one "connected" boolean is what would let the UI
// imply the system can trade from Phantom directly. It cannot.

export interface ExecutionWalletRow {
  id: string;
  address: string;
  label: string | null;
  kind: "PHANTOM_IDENTITY" | "DELEGATED_SIGNER";
  network: string;
  is_active: boolean;
  can_sign: boolean;
  verified_at: string | null;
  last_balance_lamports: number | null;
  last_balance_sol: number | null;
  last_balance_at: string | null;
  last_balance_error: string | null;
  created_at: string | null;
}

export interface NetworkStatus {
  network: string;
  is_mainnet: boolean;
  execution_permitted: boolean;
  blocking_reasons: string[];
  rpc_url_host: string;
  explorer_base: string;
  mainnet_allowed_by_config: boolean;
  note: string;
}

export interface ExecutionWalletState {
  wallets: ExecutionWalletRow[];
  identity: ExecutionWalletRow | null;
  signer: ExecutionWalletRow | null;
  network: NetworkStatus;
  key_vault_configured: boolean;
  note: string;
}

export interface BalanceRow {
  id: string;
  address: string;
  kind: string;
  network: string;
  lamports: number | null;
  sol: number | null;
  /** false means the chain could not be reached and `sol` is the last
   *  known value, not the current one. Never ignore this. */
  fresh: boolean;
  as_of: string | null;
  error: string | null;
}

export interface BalanceResponse {
  balances: BalanceRow[];
  checked_at: string;
  note: string;
}

export function getExecutionWallets(): Promise<ExecutionWalletState> {
  return fetchAPI<ExecutionWalletState>("/api/execution-wallet");
}

export function getExecutionBalances(): Promise<BalanceResponse> {
  return fetchAPI<BalanceResponse>("/api/execution-wallet/balance");
}

/**
 * Step 1 of connecting Phantom: ask the backend for a nonce.
 *
 * The MESSAGE comes back from the server and is signed verbatim. The
 * client must not build it: two constructions of the same message is how
 * verification silently starts passing against something other than the
 * challenge it was meant to prove.
 */
export function beginConnect(
  address: string
): Promise<{ address: string; nonce: string; message: string; expires_in_seconds: number }> {
  return fetchAPI("/api/execution-wallet/connect/begin", {
    method: "POST",
    body: JSON.stringify({ address }),
  });
}

export function completeConnect(
  address: string,
  signature: string
): Promise<{ wallet: ExecutionWalletRow; connected: boolean }> {
  return fetchAPI("/api/execution-wallet/connect/complete", {
    method: "POST",
    body: JSON.stringify({ address, signature }),
  });
}

export function createSigner(
  label?: string
): Promise<{
  wallet: ExecutionWalletRow;
  funding_instructions: string;
  network: NetworkStatus;
}> {
  return fetchAPI("/api/execution-wallet/signer", {
    method: "POST",
    body: JSON.stringify({ label: label ?? null }),
  });
}

export function deactivateExecutionWallet(
  id: string
): Promise<{ wallet: ExecutionWalletRow; note: string }> {
  return fetchAPI(`/api/execution-wallet/${id}/deactivate`, { method: "POST" });
}

// ── Copy-trading P&L ────────────────────────────────────────────────

export interface LedgerPnL {
  ledger: "PAPER" | "LIVE";
  open_positions: number;
  closed_positions: number;
  invested_sol: number;
  realized_pnl_sol: number;
  /** null means open positions exist that could not be priced. NOT zero. */
  unrealized_pnl_sol: number | null;
  marked_positions: number;
  unmarked_positions: number;
  marked_value_sol: number | null;
  total_pnl_sol: number | null;
  wins: number;
  losses: number;
  win_rate: number | null;
  best_trade_sol: number | null;
  worst_trade_sol: number | null;
  notes: string[];
}

export interface ExecutionCounts {
  attempted: number;
  confirmed: number;
  failed: number;
  /** Broadcast, outcome never established. NOT a failure. */
  unknown: number;
  refused: number;
}

export interface CopyTradingPnL {
  paper: LedgerPnL;
  live: LedgerPnL;
  executions: ExecutionCounts;
  combined: {
    paper_total_pnl_sol: number | null;
    live_total_pnl_sol: number | null;
    note: string;
  };
}
