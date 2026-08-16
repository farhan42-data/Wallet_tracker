# Wallet Autopilot — MASTER STATE

**This is the only current-state document.** Every other `.md` in this
repository is a historical specification. Where they disagree with this
file, this file is correct.

Last updated: 2026-08-16 (Phase G2 — Core Integrity Gate)

---

## CURRENT ARCHITECTURE

```
Helius WebSocket ─┐
                  ├─> pipeline/live.py ─┐
Historical ingest ┘                     │
                                        ├─> strategy/shared.py  ← THE evaluator
backtest_engine ────────────────────────┘        │
                                                  ├─> DecisionEngine
                                                  ├─> grading + sizing
                                                  └─> RiskEngine
                                                        │
                                                        v
                                            PortfolioSimulator
                                        (the only accounting engine)
```

Backend: Python 3.9, FastAPI, async SQLAlchemy, Alembic, Supabase Postgres.
Frontend: Next.js 14, TypeScript, Tailwind, SWR.
No Redis. No durable queue. FastAPI BackgroundTasks only.

---

## CURRENT DATABASE SCHEMA (wallet-relevant)

`tracked_wallets` — plus, added in G1/G2:
`wallet_type` (provenance), `last_ingestion_error`, `ingestion_cursor`,
`history_complete`, `ingestion_started_at`, `ingestion_completed_at`.

Every foreign key onto `tracked_wallets` is `ON DELETE CASCADE`:
`wallet_transactions`, `wallet_trades`, `source_wallet_positions`,
`signals`, `decisions`, `wallet_metrics`, `wallet_profiles`,
`wallet_score_snapshots`.

Migrations: `0001_capital_units`, `0002_wallet_provenance`,
`0003_resumable_ingestion`. All applied.

---

## CURRENT SERVICES

| Service | Responsibility |
|---|---|
| `strategy/shared.py` | **The** strategy evaluation. Live, paper, backtest and research all call it. |
| `wallets/eligibility.py` | **The** research eligibility authority. |
| `research/cohort.py` | Frozen population manifest per experiment. |
| `wallets/provenance.py` | Structural address classification. Never name-based. |
| `wallets/lifecycle.py` | Remove-from-tracking vs purge. |
| `replay/portfolio_simulator.py` | The only P&L accounting engine. |
| `intelligence/price_series.py` | Causal executable price + backward-only liquidity. |
| `intelligence/wallet_analyzer.py` | Trade reconstruction with explicit cost basis. |

---

## CURRENT API (wallet/research)

`GET/POST /api/wallets` · `GET/DELETE /api/wallets/{id}` ·
`/api/wallets/maintenance/{non-evidence,orphans}` ·
`GET /api/research/population` · `/api/research/population/preview-cohort` ·
`POST /api/research/run` · `POST /api/validation/walk-forward` ·
`GET /api/portfolio/risk`

---

## CURRENT UI

| Page | State |
|---|---|
| `/wallets` | Real. Six states, provenance, research eligibility, untrack vs delete. |
| `/risk` | Real (G2). Reads `/api/portfolio/risk`; shows UNKNOWN, not 0%. |
| `/validation` | Real. |
| `/research/tail` | Real. |
| `/analytics` | Real. |
| `/dashboard`, `/trading`, `/research` | Real. |
| `/settings` | **Read-only.** Save is disabled — no persistence path exists. |

---

## PROVEN FEATURES

- Wallet removal: unsubscribe verified before deactivation; survives
  refresh and backend restart
- Provenance classification, structural not name-based
- One eligibility authority used by validation, research and backtest
- Frozen cohorts with stable fingerprints
- Causal executable price — no interpolation, no carry-forward
- Backward-only liquidity, proven against appended future trades
- Partial-exit cost basis (the +0.4 SOL case that used to read −0.1)
- Token-to-token swaps cannot fabricate SOL trades
- Live/backtest strategy parity across wallet profiles and price conditions
- Ingestion idempotency (`ON CONFLICT`) and resume-cursor semantics

---

## UNPROVEN FEATURES

- **REAL_EXTERNAL_EVENT** — no real Helius event has ever traversed the
  pipeline. `events_received: 0`. All evidence is FIXTURE or INJECTED.
- Real-wallet end-to-end ingestion with a live interrupt/resume
- Provider timeout and 429 handling against real calls
- Per-stage latency (only total latency is measured)

---

## KNOWN DEFECTS

- `analytics/service.py` filters by `user_id` only — no provenance or
  active check. Fixtures can still appear in analytics.
- Backtest decisions are evaluated before the ledger replay, so the
  configured capital stands in for live cash at the sizing/risk stage.
- `DEFAULT_USER_ID` is scattered rather than centralised in a tenant
  context. **Single-user prototype only — not multi-user safe.**
- Migration `0003` backfilled `history_complete` from `history_ingested`.
  Those wallets' completeness was never actually proven and should be
  re-ingested before being trusted.

---

## RESEARCH RESULTS

All prior research (Phase E, Phase F) ran under conditions now known to be
wrong, and **must be re-run**:

1. It used the backtest's own decision gates, not the live strategy.
2. It used interpolated/carried-forward executable prices.
3. It used a ±30-minute liquidity window containing future volume.
4. It used partial-exit P&L that charged full cost against the remainder.
5. Phase E additionally included two fixture wallets (350 vs 290 obs).

Prior headline numbers are therefore **withdrawn**, not merely caveated.

---

## CURRENT SAMPLE

| | |
|---|---|
| Registry rows | 9 |
| Structurally valid addresses | 7 |
| **Research-eligible wallets** | **2** |
| Total settled trades (eligible) | 176 |
| Required for filter optimisation | ~300 settled OOS observations |

---

## NEXT PHASE
G3 — pending approval. Not started.

---

## PRODUCTION BLOCKERS

1. No real Helius event has ever been processed
2. No durable queue or worker recovery
3. ~940ms DB round-trip to Tokyo; live pipeline latency above target
4. Single-user only; no authentication
5. Research sample far below the size needed to justify any filter change
6. LIVE execution disabled by design
