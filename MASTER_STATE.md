# Wallet Autopilot — MASTER STATE

**This is the only current-state document.** Every other `.md` in this
repository is a historical specification. Where they disagree with this
file, this file is correct.

Last updated: 2026-08-17 — Phase G2-B, Gates I/L verified

---

## G2-B GATE STATUS

| Gate | Status | Basis |
|---|---|---|
| **A** Portfolio-state parity | **PASS** | Strategy/risk evaluated inside the chronological replay against live ledger state; future-trade regression byte-identical |
| **B** One strategy/risk path | **PASS** | Second implementation deleted; `_decide` raises for intelligent mode; no bypass field exists |
| **C** Lifecycle separation | **PASS** | decision / risk / funding / execution / settlement distinct; unfunded COPY records NO_FILL with no P&L |
| **D** Analytics boundary | **PASS** | Scope-bounded queries; per-row provenance and eligibility; research aggregates exclude non-evidence |
| **E** Frozen dataset identity | **PASS** | Fingerprint over actual observations + versions; 35 adversarial tests |
| **F** Research invalidation | **PASS** | Deterministic version comparison; VALID / STALE / UNKNOWN_IDENTITY with per-field reasons |
| **G** Real-wallet ingestion proof | **UNPROVEN** | Resume/cap/idempotency proven against the paginator contract; no live interrupt/resume run |
| **H** Real Helius event | **UNPROVEN** | `events_received: 0`. All evidence FIXTURE or INJECTED |
| **I** Per-stage latency | **PASS** | Real persisted stage timings at measured boundaries, read back via API; dedicated regression green (see VERIFICATION) |
| **J** Tenant context | **PARTIAL** | Centralised seam; **not authentication** — see below |
| **K** Frontend reality audit | **NOT_STARTED** | `/risk` and `/settings` corrected; remaining pages unaudited |
| **L** Correlation ID | **PASS** | One id on the trace and all six domain records for a COPY reaching `paper_filled`; a non-COPY is traced but fabricates nothing; regression green (see VERIFICATION) |

---

## VERIFICATION — Gates I and L (2026-08-17)

Gates I and L were held at PARTIAL until every one of these was green on
the current tree. No result below is inferred from code inspection.

| Run | Command | Result |
|---|---|---|
| Targeted entry-point | `pytest tests/integration/test_trace_entrypoint_e2e.py -q` | 15 passed, 0 failed, 0 skipped, 29m15s |
| Affected integration + unit | `pytest tests/integration/{test_activity_e2e,test_live_to_paper,test_wallet_removal}.py tests/unit/{test_g2b_observability,test_paper_executor,test_analytics,test_runtime_state}.py -q` | 127 passed, 0 failed, exit 0, 10m30s |
| **Full regression** | `pytest tests/ -v` | **652 collected, 652 passed, 0 skipped, 0 failed, 0 errors, exit 0, 26m33s** (21:07:45–21:34:19 PKT) |

The targeted run predates the SKIP-path test and so shows 15 of the
current 16; that test's first execution is inside the full regression
above, where it passed. Migrations `0001`–`0007` applied; no schema
change was made to obtain a green run, and no constraint was weakened.

**What is proven.** A COPY driven through `handle_wallet_event` produces
a PipelineTrace plus Signal, Decision, RiskEvent, TradeIntent, PaperOrder
and PaperPosition, all seven carrying one correlation id, with
`outcome_stage=paper_filled` and `event_source=FIXTURE`. A non-COPY is
still traced — it is part of the latency picture — but produces no
intent, no order and no position, and its funding/execution durations are
null rather than zero. A replayed signature yields a different
correlation id, because it is a different processing run.

**Environmental limitation.** The suite runs against a shared remote
database at roughly 940ms round trip. Earlier runs hit statement timeouts
during teardown; a wedged orphaned `uvicorn` process (PID 67400, from
Aug 15, ignoring SIGTERM, not listening, holding no database connection)
was cleared before this regression, but it was **not** the cause — it held
no pool. Contention on the shared database remains the likeliest
explanation and is not fixed. Test isolation is now correct by
construction rather than by deletion-order patching: each test owns a
user, and one raw delete cascades exactly its rows.

---

## CURRENT ARCHITECTURE

```
Helius WebSocket ─┐
Historical ingest ┘
        │
        ├─ pipeline/live.py ─────┐
        │                        ├──> strategy/shared.py   ← THE evaluator
        └─ backtest_engine ──────┘         │
             (inside replay,               ├─ DecisionEngine
              evolving ledger state)       ├─ grading + sizing
                                           └─ RiskEngine
                                                 │
                                                 v
                                        PortfolioSimulator
                                    (the only accounting engine)
```

Backend: Python 3.9, FastAPI, async SQLAlchemy, Alembic, Supabase Postgres.
Frontend: Next.js 14, TypeScript, Tailwind, SWR.
No Redis. No durable queue. FastAPI BackgroundTasks only.

---

## AUTHORITATIVE SERVICES

| Service | Owns |
|---|---|
| `strategy/shared.py` | **The** strategy evaluation — live, paper, backtest, research |
| `wallets/eligibility.py` | **The** research eligibility decision |
| `research/cohort.py` | Frozen population manifest per experiment |
| `research/dataset_identity.py` | Dataset fingerprint + validity checking |
| `services/scope.py` | Tenant identity + data admissibility |
| `wallets/provenance.py` | Structural address classification (never name-based) |
| `replay/portfolio_simulator.py` | The only P&L accounting engine |
| `intelligence/price_series.py` | Causal executable price + backward-only liquidity |
| `intelligence/wallet_analyzer.py` | Trade reconstruction with explicit cost basis |

---

## VERSIONS

`reconstruction_v2` · `price_series_v2` · `wallet_intelligence_v4` ·
`strategy_v5` · `risk_v1` · `dataset_identity_v1` · `cohort_v1`

`reconstruction_v2` and `price_series_v2` were bumped this phase because
both changed in ways that alter outcomes on identical raw data.

---

## DATABASE

Migrations `0001`–`0007`, all applied. `0007` adds
`wall_clock_span_ms` and a per-stage `*_note` column: the wall-clock span
is stored separately from `end_to_end_ms` because the two come from
different clocks and must never be subtracted from one another.
`0006` widens the trace
`*_status` columns to VARCHAR(32): `COMBINED_WITH_DECISION` is 22
characters and overflowed the original 16, which made every trace insert
fail **silently** because tracing is deliberately wrapped so it can never
fail a trading event. `0005` adds `pipeline_traces`
(one row per processing run, keyed by `correlation_id`, with real
per-stage timestamps) and a `correlation_id` column on `signals`,
`decisions`, `risk_events`, `trade_intents`, `paper_orders` and
`paper_positions`, each indexed. `0004` indexes
`decisions.wallet_id`: it was the only one of eight cascading foreign keys
without an index, so deleting a wallet full-scanned the decisions table
and timed out.

Every foreign key onto `tracked_wallets` is `ON DELETE CASCADE`.

---

## PROVEN

- Wallet removal: unsubscribe verified before deactivation; survives
  refresh and backend restart
- One strategy evaluator, structurally enforced
- Evolving portfolio state in historical evaluation, no future leakage
- Decision ≠ risk ≠ funding ≠ execution ≠ settlement
- Causal executable price; backward-only liquidity
- Partial-exit cost basis (the +0.4 SOL case that read −0.1)
- Token-to-token cannot fabricate SOL trades
- Dataset fingerprint: order-insensitive, value-sensitive
- Research invalidation on any material version change
- Analytics provenance and tenant boundary
- Correlation id proven through `handle_wallet_event` on a COPY reaching
  `paper_filled`: all six record types carry the same id
- Per-stage latency measured at real boundaries and read back via the API

---

## UNPROVEN

- **REAL_EXTERNAL_EVENT** — no real Helius event has traversed the
  pipeline
- Real-wallet ingestion interrupt/resume against live Helius
- Provider timeout and 429 handling against real calls
- Real-external latency: every measured trace is FIXTURE-labelled, not a
  real Helius event
- Real-external correlation: every trace is FIXTURE-labelled; no real
  Helius event has been traced

---

## KNOWN DEFECTS

- `DEFAULT_USER_ID` survives as an alias in `api/routes/{wallets,trading,
  portfolio}.py`. It now resolves to `scope.SINGLE_TENANT_USER_ID` and a
  regression test fails if any module re-declares it locally, but those
  routes do not yet take a `TenantContext` parameter. **J is PARTIAL.**
- **This is not multi-tenancy and not authentication.** `TenantContext`
  is a single-tenant seam that authentication can attach to later. It
  reports `NOT_IMPLEMENTED_SINGLE_TENANT`.
- Backtest decisions use configured capital for the *risk* stage's USD
  conversion reference; position and exposure limits are enforced by the
  ledger during replay.
- Migration `0003` backfilled `history_complete` from `history_ingested`.
  Those wallets' completeness was never proven and should be re-ingested
  before being trusted.

---

## RESEARCH RESULTS

**All Phase E and Phase F results remain WITHDRAWN.** They ran under a
decision path, price model, liquidity model and P&L accounting that have
all since been corrected. They are not comparable to anything produced
now and must not be revived.

Every persisted experiment predating `dataset_identity_v1` reports
`UNKNOWN_IDENTITY` — it cannot be shown to describe the current data.

---

## CURRENT SAMPLE

| | |
|---|---|
| Registry rows | 11 |
| Research-eligible wallets | 2 real (E2E fixtures excluded by marker) |
| Settled trades (eligible) | 176 |
| Required to optimise the filter | ~300 settled OOS observations |

Not sufficient to optimise anything.

---

## MEASURED LATENCY (67 traces, all FIXTURE-labelled)

| Stage | n | p50 ms | p95 ms | independently measured |
|---|---|---|---|---|
| fetch | 44 | 667.0 | 1453.8 | yes |
| parse | 44 | 0.023 | 0.054 | yes |
| decision | 42 | 0.206 | 1.281 | yes |
| risk | 2 | 0.689 | 0.925 | **no — borrowed from decision** |
| funding | 19 | 1138.4 | 2142.6 | yes |
| execution | 19 | 1699.5 | 2436.5 | yes |
| persist | 44 | 1613.4 | 5054.5 | yes (raw evidence only) |
| **end-to-end** | 67 | **19783.3** | **39768.5** | yes |
| **unaccounted** | 67 | **15846.2** | **39768.5** | residual |

Strategy and parsing are sub-millisecond. Every material cost is I/O:
database writes (funding 1.1s, execution 1.7s, persist 1.6s) and the
unaccounted residual — p50 15.8s of a 19.8s run — which is session setup
and commits outside instrumented stages. Consistent with the ~940ms round
trip. This is a **measurement, not an optimisation target for this
phase**.

## NEXT PHASE

G2-B Gate K, then G / H when a real event can be observed.
**Not** dataset expansion. **Not** strategy optimisation.

---

## PRODUCTION BLOCKERS

1. No real Helius event has ever been processed
2. No durable queue or worker recovery
3. ~940ms DB round-trip; live pipeline latency above target
4. Single-user; no authentication
5. Research sample far below the size needed to justify any filter change
6. LIVE execution disabled by design

---

## HISTORICAL DEFECTS (fixed — kept for provenance)

These statements were true of earlier revisions and are **no longer true**:

- ~~Analytics has no provenance boundary~~ — fixed in G2B-3
- ~~Backtest decisions are evaluated before the ledger replay~~ — fixed in G2B-1
- ~~`DEFAULT_USER_ID` is scattered across modules~~ — centralised in G2B-3
- ~~A config flag can bypass the shared strategy evaluator~~ — removed in G2B-1
- ~~Cohort fingerprint covers only wallet address and settled count~~ — replaced in G2B-4
