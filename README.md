# Wallet Autopilot

A research and paper-trading system for Solana wallet replication.

It answers one question:

> Given only what could legitimately be known at that moment, would copying
> this wallet's trade have been profitable after latency, slippage, fees and
> risk constraints?

Not "did a whale buy?"

**Live trading is disabled and fails closed.** The system runs in research
and paper modes only.

---

## What it actually does

```
wallet address
  → historical ingestion (Helius)
  → swap reconstruction
  → wallet intelligence (skill, recent form, trend, confidence)
  → historical backtest with real observed price prints
  → live monitoring (WebSocket)
  → decision → risk → paper execution → position → exit → P&L
```

Every stage persists a row, so any decision can be reconstructed after the
fact.

---

## Design principles

These are enforced in code, not aspirational:

**Never fabricate a value.** Missing price data returns `MISSING`, not a
guess. Unavailable portfolio equity returns `null`, not `0.00`. A wallet
with too little history returns `INSUFFICIENT_EVIDENCE`, not a passing
score.

**No look-ahead.** Wallet intelligence is computed *as of* a decision
timestamp, using only trades whose **exit** was already known then. Entering
before the cutoff is not enough. There are dedicated tests that append
spectacular future trades and assert past scores are unchanged.

**One strategy path.** `StrategyRuntime` is used by both the live pipeline
and the backtest. There is deliberately no separate "live" decision logic —
otherwise a backtest proves nothing about what the system will actually do.

**Units are explicit.** Every monetary field names its unit
(`entry_value_sol`, `pnl_usd`). The execution ledger is SOL-denominated;
USD conversion requires an explicit rate and is never inferred.

**Idempotency everywhere.** A transaction signature is the identity key. A
replayed blockchain event produces one transaction, one signal, one
decision, one paper fill — never two.

**Fail closed.** Stale data, missing liquidity, an unavailable risk engine,
or an active emergency stop all block execution rather than permitting it.

---

## Architecture

```
                    Browser (Next.js)
                          │
                    FastAPI backend
                          │
        ┌─────────────────┼─────────────────┐
        │                 │                 │
   Supabase          Helius RPC/WS       Redis*
   PostgreSQL             │            (planned)
        │                 │
        └────── intelligence → strategy → risk → paper executor
```

**Backend** — Python 3.9+, FastAPI, SQLAlchemy (async), Alembic
**Frontend** — Next.js 14, TypeScript, Tailwind, SWR
**Data** — Supabase PostgreSQL, Helius for Solana

---

## Running locally

### 1. Configure

```bash
cp .env.example .env
```

Fill in `DATABASE_URL` and `HELIUS_API_KEY` (free key at
[helius.dev](https://helius.dev)). Nothing works without those two.

### 2. Backend

```bash
cd backend
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

### 3. Frontend

```bash
cd frontend
npm install --legacy-peer-deps
npm run dev
```

Dashboard at `http://localhost:3000`, API docs at
`http://localhost:8000/docs`.

### Tests

```bash
cd backend
pytest tests/unit/          # 164 tests, no network
pytest tests/integration/   # end-to-end, requires a database
```

---

## Using it

1. **Wallets** — add a Solana address, then run ingestion. This pulls
   history, reconstructs trades, and computes skill, behavioural DNA and
   multi-horizon recent form.
2. **Research** — pick a wallet and date range, choose latency/slippage/fee
   assumptions, and run a backtest. Compare Perfect (a theoretical bound),
   Naive Delayed, Intelligent, Conservative and Adversarial.
3. **Trading** — set PAPER mode. Signals from monitored wallets flow through
   decision → risk → simulated fills.

---

## Wallet intelligence

Per wallet the system computes:

- Long-term skill and multi-horizon recent form (last 5/10/15/25/50/all)
- Skill trend (IMPROVING / STABLE / DETERIORATING) via a standardised
  difference test, not by eyeballing numbers
- Statistical confidence — Wilson intervals and a Beta-Binomial posterior,
  so 9 wins from 10 does not outrank 70 from 100
- **Survivorship-bias correction**: many memecoin wallets sell winners and
  hold losers forever, which inflates closed-trade win rates enormously. The
  score is discounted by how much of the record is unresolved, and the
  worst-case bound is reported alongside.

---

## Honest limitations

Documented because they materially affect interpretation:

- **The intelligent filter currently destroys value.** Measured against the
  unfiltered baseline it is `FILTER_HURT` — it correctly identifies that
  most skipped trades lose, but memecoin returns are fat-tailed and cutting
  variance also cuts the winners that carry the result. Filter thresholds
  are unvalidated starting points, not optima.
- **No walk-forward validation yet.** Every scoring weight is a starting
  point. Do not treat any score as calibrated.
- **Price density is the binding constraint.** Historical prices are
  reconstructed from observed swap prints, so sparse tokens yield
  interpolated entries. Each backtest reports a data-quality score; low
  scores mean low confidence.
- **Live monitoring is not fully proven.** WebSocket subscriptions are
  confirmed, but no socket-delivered event has yet completed the pipeline
  end-to-end. The chain is proven by fixture.
- **Jobs are not durable.** Ingestion and backtests use in-process
  background tasks; a crash loses them. A Redis-backed worker is the next
  step.
- **Latency.** Measured processing latency is several seconds, dominated by
  database round trips. Co-locating the backend and database is required
  before any latency-sensitive claim.

---

## Security

- Private keys and seed phrases are never requested, stored or transmitted.
- `.env` is gitignored. Only `.env.example` with placeholders is committed.
- The live executor is disabled and fails closed; enabling it requires a
  reviewed signing architecture that does not yet exist.
- Use platform environment variables in production, never committed files.

---

## Status

Research and paper infrastructure are working end-to-end. Analytics, durable
workers, and out-of-sample validation are not built yet.

The honest summary: this is a research instrument that can tell you whether
a replicable edge exists. It has not yet demonstrated that one does.

## License

Private project. Not investment advice.
