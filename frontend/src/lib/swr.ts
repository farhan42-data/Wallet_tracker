/**
 * How often the dashboard re-reads the backend.
 *
 * These intervals used to be a literal at each `useSWR` call site —
 * 2000, 5000, 6000, 10000, 15000 and 30000 across nine files, with no
 * stated reason for any of them. The visible result was that the
 * wallets table lagged: a live trade reached the database in about two
 * and a half seconds and then sat there for up to fifteen more before
 * the page asked for it, so the same event appeared on the dashboard
 * almost immediately and on the wallets page much later.
 *
 * Three tiers, chosen by how fast the underlying data can actually
 * change, and used everywhere.
 *
 * WHY POLLING FASTER IS SAFE HERE
 *
 * The backend runs a HARD ceiling of eight pooled database connections
 * with no overflow (see `core/config.py`), and one in-flight HTTP
 * request holds one connection. Polling is therefore not free and the
 * temptation to set everything to one second has to be resisted.
 *
 * Two things keep this within budget:
 *
 *   1. SWR does not poll a hidden tab. `refreshWhenHidden` is false by
 *      default and is left that way deliberately — a dashboard left
 *      open on another monitor costs nothing, so the cost scales with
 *      tabs a human is actually looking at, not tabs that exist.
 *
 *   2. `dedupingInterval` collapses duplicate requests for the same key
 *      raised by different components in the same window, so a page
 *      rendering one datum in three places still issues one request.
 *
 * If a page ever needs to be faster than LIVE, the answer is a push
 * (SSE/WebSocket) rather than a shorter interval: at some point polling
 * spends more connections on asking than on answering.
 */

/**
 * Anything that changes on a single observed trade.
 *
 * 2s is the dashboard's existing pipeline-trace cadence (§35). The
 * wallets table now shares it rather than running six times slower for
 * no stated reason — both are showing the same events.
 */
export const LIVE_MS = 2000;

/** Aggregates and summaries — real movement, but not per-event. */
export const STEADY_MS = 10000;

/** Populations, eligibility, historical lists. Rarely change. */
export const SLOW_MS = 30000;

/**
 * Defaults applied to every hook through `SWRProvider`.
 *
 * `keepPreviousData` is the one that matters for how the UI feels:
 * without it every refresh flips the table back to its loading state
 * and the numbers flicker. With it, the previous values stay on screen
 * until the new ones arrive, so a 3s poll reads as a live number rather
 * than a strobe.
 */
export const swrDefaults = {
  revalidateOnFocus: true,
  revalidateOnReconnect: true,
  keepPreviousData: true,
  // Wider than the backend's measured request time. The activity read
  // takes ~2.2s against Supabase Tokyo (p95 ~3.1s), so a focus
  // revalidation can easily fire while a poll is still in flight;
  // deduping over a window that covers a typical request collapses it
  // into the one already running. SWR restarts a refresh timer only
  // after a request settles, so polls themselves never stack.
  dedupingInterval: 2000,
  errorRetryCount: 3,
} as const;
