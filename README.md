# Wallet Autopilot

Solana copy-trading. It watches wallets you choose, detects their swaps in
real time, decides whether to copy each one, and mirrors the exit when the
source sells.

```
MONITORED WALLET
  → real-time detection (Helius WebSocket)
  → durable observation
  → parse + BUY/SELL classification
  → decision (score) → risk (deterministic veto)
  → execution → position
  → source wallet exits → our position exits
  → dashboard
```

**This loop is verified, not asserted.** Two real mainnet round trips from a
monitored wallet were driven through the production path — receive boundary,
inbox worker, parser, decision, risk, fill, position, mirrored exit —
closing at **+42.02%** and **−1.24%**. Replaying a signature creates
nothing; a restart preserves every count.

**Trading mode is PAPER.** Live execution is architecturally complete and
deliberately not switched on. See [Trading modes](#trading-modes).

---

## Design principles

Enforced in code, not aspirational. Each exists because its absence caused a
real defect.

**Never fabricate a value.** Missing price data returns `MISSING`. Portfolio
equity with no execution wallet returns `null`, not `0.00`. An unpriceable
position shows "unpriced" with the reason, because `0` claims a position is
worthless when the truth is that a quote could not be obtained.

**No look-ahead.** Wallet intelligence is computed *as of* a decision
timestamp, using only trades whose **exit** was already known then. Tests
append spectacular future trades and assert past scores are unchanged.

**One strategy path.** `StrategyRuntime` serves both the live pipeline and
the backtest. A separate "live" decision path would mean the backtest proves
nothing about what the system actually does.

**Units are explicit.** Every monetary field names its unit
(`entry_value_sol`, `realized_pnl_sol`). The ledger is SOL-denominated; USD
requires a live oracle and is reported as `null` rather than converted
through a constant and presented as a measurement.

**Idempotency everywhere.** The transaction signature is the identity key. A
replayed event produces one transaction, one signal, one decision, one fill
— never two.

**Fail closed.** Stale data, an unavailable risk engine, a missing signer or
an active emergency stop all block execution rather than permitting it.

**Paper and live are never summed.** They are separate ledgers reported side
by side. A simulated fill paid no slippage, no priority fee, and could not
have failed; adding it to real money describes no portfolio that exists.

---

## Architecture

```
                    Browser (Next.js 14)
                          │  same-origin /api proxy
                          │  (attaches the bearer token server-side)
                    FastAPI backend
                          │
        ┌─────────────────┼──────────────────┐
        │                 │                  │
   Supabase          Helius RPC/WS      Jupiter
   PostgreSQL      (events + history)  (quotes, token metadata)
        │                 │
        └──── inbox → parse → decision → risk → execution → position
```

**Backend** — Python 3.12, FastAPI, SQLAlchemy (async), Alembic
**Frontend** — Next.js 14, TypeScript, Tailwind, SWR
**Data** — Supabase PostgreSQL, Helius for Solana, Jupiter for routing

### The durable path

Events are **not** processed on the socket. `receive_observation` does one
indexed INSERT and returns; everything else happens later in a worker under
a lease and a generation fence.

```
listener → event_observations (durable)
             ↓  claim (TXN A: ownership, generation, lease)
           provider fetch + parse        ← no transaction open
             ↓  TXN B: evidence, decision chain, effects, fence
           COMMIT or total rollback
```

The fence is the **last** statement inside TXN B. If a newer generation has
taken the observation, `complete()` matches zero rows and every downstream
write rolls back with it. This is why a restart mid-flight loses nothing:
an observation received before a shutdown is processed after it.

---

## Running locally

Two terminals. The backend must be up first — the frontend proxies to it.

```bash
# 1. configure
cp .env.example .env      # fill DATABASE_URL and HELIUS_API_KEY

# 2. backend  (terminal 1)
cd backend
python3.12 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload --port 8000

# 3. frontend (terminal 2)
cd frontend
npm install
npm run dev
```

Dashboard at `http://localhost:3000`, API docs at `http://localhost:8000/docs`.

> `npm run dev` must be run from `frontend/` — there is no `package.json` at
> the repository root.

> Don't run `npm run build` while `npm run dev` is running. Both write to
> `.next` and the build fails with a misleading "Failed to collect page
> data".

### Tests

```bash
cd backend
pytest tests/unit          # 1901 tests, no network
pytest tests/integration   # 343 tests, needs a database
```

**2244 tests, on Python 3.12** — the version CI and the Dockerfile use.
Running them on 3.9 passes too but proves less: the pins were once declared
"3.9 compatible" while production ran 3.12, and `pandas 2.0.3` has no 3.12
wheel at all.

The integration suite needs the local test database:

```bash
docker compose -f docker-compose.test.yml up -d   # postgres on :5433
```

---

## Using it

### 1. Add a wallet

Wallets → **+ Add Wallet**. You choose when monitoring starts:

| Choice | What happens |
|---|---|
| **After the history loads** (default) | Backfill and score first, then monitor. Its first trades can be copied immediately, but trades during the backfill are missed. |
| **Immediately** | Subscribe now, load history in parallel. Nothing is missed, but until the history is scored the engine returns `WATCH` rather than copying. |

Either way the wallet **is** monitored: a new wallet is created `INGESTING`,
`status_after_ingestion` promotes it to `MONITORING` when the backfill
finishes, and the reconciler subscribes it within 30 seconds. The choice
only changes *when*, never *whether*.

### 2. Watch what it holds

Click any wallet address to expand its holdings. Two sources, shown
separately and **never merged**:

- **On chain** — SOL balance and token accounts read live from mainnet.
  What the wallet demonstrably owns. No entry price; the chain does not
  record what you paid.
- **Our reconstruction** — open trades rebuilt from parsed swaps. Has entry
  price and cost, but only sees swaps we could decode.

Merging them would need a rule for which one wins, and every such rule is
wrong somewhere the reader cannot see. Side by side, a disagreement is
visible — and that disagreement is the useful part. A position we call open
that the chain says is gone is flagged **"sold — exit missed"**: an exit the
parser failed to detect.

### 3. Trade

Trading → choose a mode. Signals from monitored wallets flow through
decision → risk → execution.

---

## Trading modes

| Mode | What it does |
|---|---|
| **OFF** | Wallets are still watched and trades still recorded, but no decision chain runs and nothing is copied. |
| **PAPER** | Full simulation. A source BUY opens a simulated position at a modelled fill; a source SELL closes it. Keeps a book with P&L. No real money. |
| **SHADOW** | Decisions only. Scores, risk verdicts and trade intents are produced and stored exactly as in PAPER, but **no** simulated order or position is written — see what it would do without accumulating a simulated portfolio. |
| **LIVE** | Real transactions signed by the delegated wallet and broadcast to Solana. Real money. |

Mode is **database state**, not an environment variable. `TRADING_MODE` in
`.env` is only a seed default; the authoritative value lives in
`system_runtime_state` and survives restarts.

---

## Decisions: why a trade was copied or skipped

Two numbers decide it, and confusing them is the most common misreading of
this dashboard.

1. **`copy_score`** (0–100) against `MIN_COPY_SCORE` (default 70):
   `≥70` → COPY, `≥56` → WATCH, below → SKIP.
2. **The risk engine**, which is deterministic and can **veto a passing
   score**.

So two rows can both read `71.3` and end differently:

> Score 71.3 cleared the copy threshold of 70, but the risk engine vetoed
> it: Position would be 76.2% of observed liquidity ($6), above the 2.0%
> limit

Every decision row carries that one-sentence reason. The sentence is
*measured*, not inferred — an older row recorded `COPY` at 68.9 against
today's threshold of 70 says so explicitly rather than claiming it cleared
a bar it did not.

---

## Execution: how unattended trading is possible at all

Three things that are **not** the same, kept as separate rows so they cannot
be confused:

| | |
|---|---|
| `tracked_wallets` | Public addresses we **observe**. Somebody else's wallet. We hold nothing and can act for nothing. |
| `PHANTOM_IDENTITY` | Your own address, proven by an ed25519 `signMessage` over a server-issued nonce. Identifies the account. **Carries no authority to move anything.** |
| `DELEGATED_SIGNER` | A keypair generated by the backend, secret encrypted at rest. The **only** kind that can sign. |

Phantom signs one transaction, in response to one click, in an open tab.
There is no Solana equivalent of an ERC-20 allowance, so unattended
execution requires a key the backend actually holds. That is a real custody
decision, bounded two ways: the delegated wallet holds a working balance
only (your holdings stay in Phantom), and the key is AES-256-GCM encrypted
with a wrapping key that lives only in the environment — a database dump is
ciphertext.

Plaintext key material exists inside exactly one function body,
`signer.sign_transaction`. It is never returned, logged, or attached to a
result object, and `tests/unit/test_execution_key_secrecy.py` fails if that
changes.

### Going live requires four deliberate switches

| Variable | Value |
|---|---|
| `TRADING_ENABLED` | `true` |
| `EXECUTION_NETWORK` | `mainnet-beta` |
| `EXECUTION_ALLOW_MAINNET` | `true` |
| `EXECUTION_KEY_ENCRYPTION_KEY` | generate with `python -m app.services.execution.keyvault` |

Plus a funded signer, plus setting the mode to LIVE. They are separate on
purpose: one typo must not be able to move funds.

> **`EXECUTION_KEY_ENCRYPTION_KEY` cannot be recovered.** It wraps the
> signing key; losing it strands whatever that wallet holds. Back it up
> somewhere that is not your hosting platform.

> **Devnet cannot copy mainnet trades.** Monitored wallets trade on mainnet
> and Jupiter has effectively no devnet liquidity, so a devnet signer can
> never fill a copy of a real trade. This is a configuration choice, not a
> defect.

---

## Configuration

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | `postgresql+asyncpg://…`. Supabase **session pooler, port 5432** — not 6543. |
| `ENVIRONMENT` | yes | `production` outside development. Anything else leaves the auth gate permissive. |
| `HELIUS_API_KEY` | yes | Without it the listener does not start; the API still serves and reports the degraded state. |
| `EXECUTION_API_TOKEN` | yes | ≥16 chars. Guards every route that can spend, mint a key, or purge evidence. Must match the frontend's copy. |
| `JUPITER_QUOTE_URL` | no | Defaults correctly. The old `quote-api.jup.ag/v6` is dead. |
| `CORS_ORIGINS` | no | The dashboard proxies server-side and is same-origin, so it needs no entry. |
| `REDIS_URL` | no | Health reporting only. |

Frontend (`frontend/.env.local`):

| Variable | Notes |
|---|---|
| `BACKEND_ORIGIN` | Where the Next **server** reaches the API. Read in Node, never sent to the browser. |
| `EXECUTION_API_TOKEN` | Same value as the backend. Consumed server-side by the proxy. |

**Neither may be prefixed `NEXT_PUBLIC_`.** Every `NEXT_PUBLIC_*` value is
inlined into the JavaScript bundle at build time and readable by anyone who
loads the page. A shared secret that ships to every visitor is not a secret.

---

## Deployment

Backend → Railway. Frontend → Vercel. Backend first; the frontend needs its
URL.

**Railway**: root directory `backend`, builder Dockerfile. `railway.json`
supplies the start command (`alembic upgrade head && uvicorn …`), so a
deploy that ships a migration applies it — and a failed migration correctly
fails the deploy.

**Vercel**: root directory `frontend`, framework Next.js. Decline the
multi-service "Services" preset; the backend does not belong on Vercel.

Full detail, including why replicas must stay at 1, is in
[`backend/DEPLOY.md`](backend/DEPLOY.md).

### `numReplicas` is 1, and that is a correctness constraint

Not a cost decision. Three things break with a second instance:

- **The connection budget.** Supabase's session pooler admits 15 client
  connections; the application ceiling is 8 with no overflow. Two instances
  ask for 16 and the pooler refuses everything, including diagnostic
  connections. This has already locked operators out of the database once.
- **The WebSocket listener** is a module-level singleton owning one
  subscription set. A second instance double-subscribes every wallet.
- **The background loops** (marker, reconciler, intelligence refresher) hold
  no lease. Two of each is duplicated work on the same rows.

The execution worker is the exception — it is generation-fenced and would be
safe. It is the only one.

---

## Wallet intelligence

Per wallet:

- Long-term skill and multi-horizon recent form (last 5/10/15/25/50/all)
- Skill trend (IMPROVING / STABLE / DETERIORATING) via a standardised
  difference test, not by eyeballing numbers
- Statistical confidence — Wilson intervals and a Beta-Binomial posterior,
  so 9 wins from 10 does not outrank 70 from 100
- **Survivorship-bias correction.** Many memecoin wallets sell winners and
  hold losers forever, which inflates closed-trade win rates enormously. The
  score is discounted by how much of the record is unresolved, and the
  worst-case bound is reported alongside.

---

## Token metadata

Symbols and icons come from Jupiter's public token search — free, no API
key, and deliberately **not** Helius: those credits are finite and, on the
free plan, exhaustible. This deployment reached 1,000,000/1,000,000 and the
WebSocket the copy loop depends on began returning 429. Cosmetic lookups
must not compete for the scarce resource.

**Token symbols and icons are attacker-controlled.** Anyone can mint a token
and name it anything. Real examples from one monitored wallet's own token
accounts: `UNCIHLL`, `NOTlHNG` (capital-I for lowercase-l), `GP̵S` (a
combining overlay), and one symbol consisting solely of U+3164 HANGUL FILLER
— invisible, so the row rendered blank and looked broken rather than
hostile.

Handling:

- A symbol with no visible characters is refused; the mint address is shown.
- Icon URLs are https-only. An over-long URL is refused, not truncated — a
  cut URL can never load but looks valid to every later reader.
- Icons load with `referrerPolicy="no-referrer"`, because otherwise the
  browser announces the hostname of a private trading dashboard to whoever
  minted a spam token.
- **Impersonation is not defended against, deliberately.** A token calling
  itself `USDT` from an unknown mint cannot be told from real USDT by
  inspecting the string, and a confusable-character blocklist would reject
  legitimate non-Latin names. The defence is structural: every screen shows
  the mint address beside the symbol. **Identity is the address; the symbol
  and icon are only labels.**

---

## Honest limitations

Documented because they materially affect interpretation.

- **The intelligent filter currently destroys value.** Measured against the
  unfiltered baseline it is `FILTER_HURT` — it correctly identifies that
  most skipped trades lose, but memecoin returns are fat-tailed and cutting
  variance also cuts the winners that carry the result. Thresholds are
  unvalidated starting points, not optima.
- **No walk-forward validation yet.** Every scoring weight is a starting
  point. Do not treat any score as calibrated.
- **Price density is the binding constraint.** Historical prices are
  reconstructed from observed swap prints, so sparse tokens yield
  interpolated entries. Each backtest reports a data-quality score.
- **Latency is dominated by the database.** Measured round trips to Supabase
  Tokyo are ~1s, and the activity read takes ~2.2s (p95 ~3.1s). Co-locating
  the backend with the database is required before any latency-sensitive
  claim. Deploy near your Supabase region.
- **USD figures are unavailable by design.** `SOL_USD_REFERENCE_RATE` is a
  configured constant, not a feed. Converting through it would dress a guess
  as a measurement, so USD fields are `null` and say why.
- **Some reconstructed exits are missed.** The holdings panel flags
  positions we call open that the chain says are closed. The parser does not
  decode every venue.

---

## Security

- Private keys and seed phrases are never requested from the user, and never
  stored in source, `.env`, the database, or logs.
- The delegated signing key is AES-256-GCM encrypted at rest with an
  environment-held wrapping key. The AAD binds ciphertext to the wallet
  address, so a row lifted into another wallet fails to authenticate.
- Secrets are scrubbed from **both** log paths. The structlog chain was
  covered; the stdlib path was not, and httpx logs full request URLs at INFO
  — so the provider API key was written in plaintext on every transaction
  fetch. The filter is attached to the root logger's *handlers*, because a
  filter on the logger itself does not see records propagated from child
  loggers like `httpx`.
- Every route that can spend, mint a key, or purge evidence requires the
  bearer token. Routes that **reduce** exposure — pause, emergency stop,
  cancel — deliberately do not: a safety control that can refuse its
  operator is not a safety control.
- `.env*` is gitignored in its entirety, with `.env.example` the single
  exception. The archive builder scans every member for credential-shaped
  content and refuses to produce an archive that contains any.

---

## Robinhood Chain (in progress)

The system is being ported to **Robinhood Chain** — an EVM L2 whose
mainnet launched 1 July 2026 and where memecoins, not tokenised stocks,
drive most activity. That is the same market structure this system was
built for. The full plan, including token design, is in
[`ROBINHOOD_CHAIN_MIGRATION.md`](ROBINHOOD_CHAIN_MIGRATION.md).

**Solana remains the only chain the running system trades on.**
`DEFAULT_CHAIN` is `SOLANA` and nothing below is wired into the live
pipeline.

| Phase | State |
|---|---|
| 0 — chain-neutral seam | **done** |
| 1 — read-only EVM provider | **done** |
| 2 — wallet history | **done** — no indexer needed |
| 3 — listener | **done** — polling live, WSS ready |
| 4 — paper trading on Robinhood Chain | not started |
| 5-8 — routing, signer, live, recalibration | not started |

### What phases 0 and 1 actually built

`blockchain/chains.py` — a `Chain` enum, per-chain address validation
(base58 vs `0x`+40 hex), EIP-155 chain IDs (4663 / 46630), and the
identity of each chain's native asset. `ParsedTransaction` gained
chain-neutral read aliases (`tx_id`, `block_number`, `fee_native`,
`value_native`) over the Solana-named fields; nothing was renamed,
because six of its eight construction sites are in tests and the gate
for that phase was that every existing test passes untouched.

`blockchain/robinhood_provider.py` — reads and decodes Robinhood Chain
over public JSON-RPC. Verified against live mainnet in both directions,
with fee and amounts matching a hand computation from the raw hex:

```
BUY   0.006481 ETH  ->  279,704.7274215438 tokens
SELL  604,453.8694 tokens  ->  0.0228687426 ETH
```

Three findings worth recording, because each was only discoverable by
running real data through the code:

- **Exits are invisible to logs.** A sell into native ETH ends with the
  router unwrapping WETH and forwarding ETH by internal call, and
  internal calls emit no log. Netting transfers alone sees a token leave
  and nothing arrive, so a real exit reads as "not a swap" — the SELL
  half of the copy loop. Tracing would answer it properly; the public
  endpoint offers neither `debug_traceTransaction` nor
  `trace_transaction`, so the unwrap is inferred from a WETH burn inside
  a transaction the wallet sent, and the limits of that inference are
  written at the code.
- **`classify_parsed` was chain-bound.** It compared against `SOL_MINT`,
  so a correctly parsed EVM sell fell through to `TOKEN_SWAP`. Native
  asset identity now lives in the seam.
- **Decimals are read, never assumed.** USDG on this chain uses 6, not
  18. A default would misreport an amount by a factor of a trillion on a
  number the system sizes positions from, so an unscalable amount is
  omitted rather than guessed.

### Phase 2: wallet history without an indexer

The plan assumed this needed Bitquery or Alchemy, and Phase 1 raised an
unsupported-operation error saying so. That was half right and worth
correcting: a node cannot list transactions **by sender**, but ERC-20
`Transfer` indexes `from` and `to` as **topics** — and token movement is
exactly what a swap is. Two topic-filtered `eth_getLogs` queries per
block range find both sides.

So history works on the public endpoint with **no indexer and no API
key**, which keeps a third party out of the path entirely. Verified
against a real wallet on mainnet — 12 transactions in 23s, correctly
split 3 BUY / 3 SELL, including a complete round trip in one token
(bought at blocks 58743946 and 59096414, sold three times at
59097782-59097873).

The costs are stated rather than hidden: only transactions with an
ERC-20 transfer involving the wallet are visible (a pure-ETH send is
not, and is not a swap); deep history is slow because the endpoint
rate-limits hard; and a failed chunk is logged and skipped rather than
aborting, because a truncated history that looks complete is worse than
a noisy one.

ERC-20 balance enumeration still returns native balance only. EVM has no
"enumerate my tokens" call, unlike Solana's token accounts.

### Phase 3: real-time detection

Verified live on mainnet — **four real trades detected in 28 seconds**,
each carrying `REAL_EXTERNAL` provenance and handed to the same durable
receive boundary the Solana listener uses. The listener does one thing:
detect, and hand the fact over. Claiming, leasing, fencing, parsing,
deciding and executing already exist and never learn which chain
produced the row.

**The documented WebSocket is not what it looks like.**
`wss://feed.mainnet.chain.robinhood.com` is an *Arbitrum sequencer
feed*, not JSON-RPC. Probed directly: it ignores `eth_subscribe` and
pushes frames whose `blockNumber` is the **L1** block and whose `l2Msg`
is a base64, batched, Arbitrum-encoded blob. Extracting transactions
from it means reimplementing a meaningful part of an Arbitrum node.

So there are two transports:

| Transport | Needs | Measured |
|---|---|---|
| **Polling** (default) | nothing | 4 events in **28s** |
| **WebSocket** `eth_subscribe` | `ROBINHOOD_WS_URL` (e.g. Alchemy) | 4 events in **4s** |

Both verified against mainnet. Alchemy's `wss://robinhood-mainnet.g.alchemy.com/v2/<key>`
does speak `eth_subscribe`; the chain's own `feed.*` URL does not.

Polling is the default deliberately: requiring an API key before
anything could be demonstrated would have made this phase unverifiable.
Set a WebSocket URL and it upgrades.

Detection uses the same ERC-20 topic filters as the history scan, so a
wallet's backfill and its live feed cannot disagree about what counts as
a trade. Two details are load-bearing: scans re-read a few blocks
(`POLL_OVERLAP_BLOCKS`) because a skipped block is a missed trade that
nothing recovers, while a repeated one is free — and a detection is only
counted as received once the boundary confirms it, because the Solana
listener once recorded events locally first and a swallowed exception
consumed them permanently.

## Status

The copy-trading loop is operational and verified end to end in PAPER on
real mainnet data. Live execution is architecturally complete and switched
off.

What is proven: detection, durable ingestion, parsing, classification,
decision, risk, paper fill, position, mirrored exit, idempotency, restart
safety.

What is not: that a replicable edge exists. This system can now tell you —
that was always the point.

## License

Private project. Not investment advice.
