# Wallet Autopilot — MASTER STATE

**This is the only current-state document.** Every other `.md` in this
repository is a historical specification. Where they disagree with this
file, this file is correct.

Last updated: 2026-08-16 — Phase G2-B, Gates E/F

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
| **I** Per-stage latency | **NOT_STARTED** | No stage timestamps persisted anywhere |
| **J** Tenant context | **PARTIAL** | Centralised seam; **not authentication** — see below |
| **K** Frontend reality audit | **NOT_STARTED** | `/risk` and `/settings` corrected; remaining pages unaudited |
| **L** Correlation ID | **NOT_STARTED** | No `correlation_id` exists in the codebase |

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

Migrations `0001`–`0004`, all applied. `0004` indexes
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

---

## UNPROVEN

- **REAL_EXTERNAL_EVENT** — no real Helius event has traversed the
  pipeline
- Real-wallet ingestion interrupt/resume against live Helius
- Provider timeout and 429 handling against real calls
- Per-stage latency (only total latency measured)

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

## NEXT PHASE

G2-B Gates I / K / L, then G / H when a real event can be observed.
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
