# Wallet Autopilot — MASTER STATE

## Documentation authority

Authority runs in this order, highest first:

1. **Actual repository code**
2. **Actual migrations and database schema**
3. **Actual behavioural test / runtime evidence**
4. `MASTER_STATE.md` (this file)
5. `Wallet_Autopilot_Project_Continuity.md`
6. Historical specifications and directives (`AI_WALLET_AUTOPILOT.md`,
   `V3`–`V8`, `WALLET_SCORING_SPEC.md`, `IMPLEMENTATION_STATUS.md`)
7. Previous AI reports

**If this file disagrees with code, migrations, tests or runtime
evidence, the evidence wins and THIS FILE IS WRONG and must be
corrected.** This document is a summary of verified reality, never a
substitute for it, and never a source of truth in its own right. It has
already been wrong twice — it claimed 1349 tests when the suite had
1574, and migrations `0001`–`0007` when the repository head was `0009`.

Among documents this file outranks every other `.md` here; that is a
statement about the other documents, not a claim to outrank the code.

Last updated: 2026-08-21 — **REAL EXECUTION EXISTS.** The system can now hold an execution wallet, sign, submit and confirm a Solana swap, and record the result in the real ledger. Delegated signing keypair, AES-GCM encrypted at rest with an environment-held wrapping key; Phantom connects as a verified IDENTITY and never as a signer. Live execution runs in a NEW durable worker behind a generation fence, not inline, because a swap is network work that must not sit inside the pipeline transaction. Migrations `0015` (execution wallet + real ledger columns) and `0016` (claimable intents). Monitoring is no longer gated on historical analysis succeeding. Mark-to-market and per-ledger P&L implemented; paper and live are never summed. **2036 local tests pass** (3 known `test_gate_h_runner` failures occur iff a `uvicorn app.main` process is running concurrently). **Devnet-verified path is BUILT and unit-tested; no transaction has yet been broadcast to any chain.** Previously: **Connection budget verified**: capacity is 15 CLIENT slots (measured); retained upstream backends are reusable, not consumed. Single-process deployment stated explicitly. Overlapping-load latency is link contention, not pool starvation. Previously: **End-to-end pipeline PROVEN** on a real PUMP_AMM swap: boundary -> durable record -> worker -> parse -> BUY -> scope -> strategy -> sizing -> risk -> decision -> paper fill -> dashboard. Fixed: the durable path could never classify a swap. Previously: **Live Activity latency 14.8 s -> 2.5 s p50.** Previously: **Remote schema aligned 0007 -> 0014.** Supabase is at repository head; `/api/activity` returns 200. Previously: **Frontend/backend connectivity.** Errors now reach the browser AS errors; CORS deliberate and port-tolerant. Migration `0014` regressed `/api/activity` against the un-migrated remote — OPEN. Previously: **Copy-trading core: sizing, scope, monitoring.** P0-19 (MONITORING wallets never subscribed) CLOSED. Position sizing rebuilt for a 1 SOL book. Liquidity veto replaced with conservative sizing. Migration `0014`. 1880 tests pass.

---

## TWO P0 DEFECTS IN THE EXECUTION LAYER — FOUND AND FIXED (2026-08-21)

Both were introduced by the execution work earlier the same day, found
by an independent review, and **verified against the code before being
accepted**. Recorded here because one of them was documented as working
while it was not — the exact failure this file's discipline exists to
catch, committed in this file's own vicinity.

### P0-A — the system could buy and could never sell. CLOSED.

`execution/live.py` defined `execute_entry` and nothing else. The SELL
branch in `pipeline/live.py` called `paper_executor.submit_exit`
UNCONDITIONALLY, and `find_open_positions_for_token` queried
`PaperPosition` only. Every `is_open = False` write in the codebase
targeted `PaperPosition`, `portfolio_simulator`, or source-wallet trade
reconstruction — **nothing ever closed a `UserPosition`**.

In LIVE mode: source sells -> a SIMULATED position closes -> the real
tokens stay in the delegated wallet permanently, marked to market
forever. `activity/service.py` returned a `LIVE_EXIT_FILLED` status that
no code path could produce, which is the tell: a status nothing can
reach is a feature nothing implements.

Fixed with `execute_exit` + `execution/live_positions.py`, routed
through the same `route_entry` the entry path uses.

**Exits deliberately bypass every entry gate.** The notional cap bounds
NEW risk and would make an oversized position unclosable; the daily
count would trap capital until midnight; scope decides what may be
ENTERED, so a token added to the deny list after purchase must still be
sellable. The rule: *anything that can stop you buying must never stop
you selling.* Exit intents also carry no TTL — an entry expires because
a stale price is a different trade, but a late exit is still the right
trade.

Only a CONFIRMED sale closes a position. FAILED, UNKNOWN and refused
exits leave `is_open` True, because the tokens are still there and a
later attempt must find them.

### P0-B — a crash between broadcast and record re-bought. CLOSED.

`trade_intents` had no signature column. `send_transaction` runs with no
session open (correctly — the network must stay outside transactions),
so the signature existed only as `LiveAttempt.signature` in process
memory until TXN B. A process killed in that window left a row in
`SUBMITTING` with no record of what had been sent; 240s later the lease
expired and the claim query's second branch re-claimed it and broadcast
a SECOND buy.

`may_retry`-is-False-once-a-signature-exists is a real guard and was not
the answer: it is an in-process object and cannot survive SIGKILL.

**The comment at `position.py` claiming a dying process "leaves a
durable row, and the outcome of the signature it already sent can be
established later" was FALSE as written.** Nothing persisted the
signature. That comment is now true.

The fix rests on a property worth stating: **a Solana signature is
knowable before broadcast.** It is the ed25519 signature over the
transaction's message, and ed25519 is deterministic (RFC 8032) — so it
is fully determined once the transaction is SIGNED. Verified directly:
signing the same message twice yields an identical 88-char base58
signature. The order is now

    sign -> extract signature -> COMMIT it -> simulate -> send

The signature write is fenced on `claim_generation` and on
`submitted_signature IS NULL`, so a stale worker cannot stamp a row it
no longer owns and a second write cannot orphan an outstanding
transaction. The reclaim branch excludes any intent carrying a
signature.

`execution/recovery.py` then resolves orphans against the chain —
`getSignatureStatuses` with `searchTransactionHistory` — to CONFIRMED
(creating the position, so a real holding stops being invisible to the
exit path), FAILED, or UNKNOWN after 15 minutes. Reconciliation was
chosen over "mark UNKNOWN and stop" because an unrecorded on-chain
position can never be exited, which is the same capital trap as P0-A.

Migration `0017_intent_submitted_signature`. Its downgrade refuses while
any broadcast is unresolved.

### Also closed in this pass

- **Auth on money-moving routes.** `Depends(get_db)` was the ONLY
  dependency in any route: anything reaching :8000 could mint a signing
  wallet or switch to LIVE. `api/auth.py` adds a shared-secret bearer
  token on execution and trading-mode WRITES, compared with
  `hmac.compare_digest`. Read-only routes stay open — putting a token in
  the browser bundle to read the activity feed would leak it while
  protecting nothing. Not authentication, and does not pretend to be;
  it replaces "the TCP port" as the boundary. Unset in development:
  allowed and warned on every request. Unset elsewhere: 503.
- **Runtime drift.** `backend/venv` was Python 3.9.6 while the
  Dockerfile builds `python:3.12-slim` — every passing test validated an
  interpreter that never ships. `venv312` added and
  `scripts/test-local.sh` now prefers it. numpy/pandas/scipy pins were
  exact and 3.9-specific (pandas 2.0.3 has no 3.12 wheel); now ranges.
- **`cryptography` pinned explicitly.** It arrived only as an extra of
  `python-jose`, so the encryption protecting a funded wallet's private
  key depended on another package's optional dependency.

### Test evidence

**2070 passed**, 3 failed — the 3 are the documented
`test_gate_h_runner` case, which occurs iff a `uvicorn app.main`
process is running concurrently; one was (PID 76182) and the
failure text is that refusal itself. Run on **Python 3.12**, the
interpreter the Dockerfile deploys, for the first time.

29 integration tests on the execution queue against real Postgres
(including a 5-way concurrent claim race and the full crash-window
sequence), 24 unit tests on the exit path, 24 on live-execution
safety, 22 on key secrecy, 17 on P&L. Auth verified across all 7
cases: dev-open, prod-503, missing header, wrong token, correct
token, wrong scheme, short token. Frontend `tsc --noEmit` clean.

### Fault injection — 7 mutations on the new code

CAUGHT: reclaim guard removed; signature write unfenced; signature
overwritten; unconfirmed sale closes a position; worker refuses SELL
again; notional cap applied to exits; live finder returns simulated
rows.

Two mutations SURVIVED first time, and both were **test** defects:

1. `notional cap applied to exits` — the mutation put the cap at module
   scope while the test reads `inspect.getsource(execute_exit)`. Invalid
   mutation; re-run correctly inside the function, it was caught.
2. `live finder no longer excludes paper` — the test created a
   `PaperPosition`, which that query never reads under any
   circumstances, so it passed with the filter deleted. `UserPosition.
   is_paper` DEFAULTS TO TRUE, so the real risk is a simulated row in
   the real table. Test rewritten; mutation now caught.

A third mutation on the sell-routing was survivable because the exit
tests were purely structural — they asserted the branch CALLS
`route_entry`, not that the answer is honoured. Behavioural integration
tests were added against real Postgres.

### STILL NOT VERIFIED after this pass

- No transaction has been broadcast to any chain. The exit path has
  never sold anything, on devnet or mainnet.
- Jupiter has still never been contacted; `jup.ag` does not resolve from
  this environment.
- The recovery pass has never reconciled a real orphan, because no real
  transaction has ever been in flight.

---

## REAL EXECUTION ARCHITECTURE (2026-08-21)

**Status: implemented, unit- and integration-tested, fault-injected.
NOT yet exercised against any chain.** No transaction has been broadcast
to devnet or mainnet. Everything below describes code that exists and
passes tests, not evidence from a live swap.

### The gap this closed

The audit found the observation half of the product complete and the
execution half absent. `WalletSigner` and `ExecutionProvider` were ABCs
in `blockchain/providers.py` with zero implementations; there was no
transaction builder, no submitter and no confirmation poller.
`live_execution_supported()` returned `False` unconditionally,
`LiveExecutor.submit_entry` always refused, and the Phantom button was
`disabled` with no wallet adapter mounted. `user_positions` and
`executions` — the tables built for real trades — held zero rows and
lacked the columns to describe one.

### Three things that are not the same thing

Made structural rather than restated in prose:

| | |
|---|---|
| `tracked_wallets` | public addresses we OBSERVE |
| `execution_wallets` kind `PHANTOM_IDENTITY` | the user's own address, proven by an ed25519 signature over a **server-issued** nonce. Funds the signer. **No signing authority.** |
| `execution_wallets` kind `DELEGATED_SIGNER` | backend-held keypair. The only thing that can sign. |

A CHECK constraint refuses key material on any row that is not a
signer, so an identity row cannot acquire signing power by any write
path. A partial unique index allows at most one active signer per
`(user, network)` — two would split the book across two balances while
every P&L figure still reported one portfolio.

### Why a delegated key at all

Phantom signs one transaction, in response to one click, in an open
tab. Solana has no standing spend approval — no ERC-20-allowance
equivalent — so unattended copy trading is **not achievable with
Phantom as the signer**, by anyone. That was put to the user as an
explicit decision; they chose the delegated keypair, devnet-first.

The custody trade is bounded twice: the signer holds only the working
balance the user sends it (main holdings stay in Phantom), and the key
is never at rest in a usable form. `EXECUTION_KEY_ENCRYPTION_KEY` lives
in the environment, not in `Settings` — settings objects get repr'd into
tracebacks and serialised by fixtures — and the AAD binds each
ciphertext to its wallet address, so a row lifted into another wallet
fails to authenticate. A database dump is ciphertext.

**Stated honestly: this is not an HSM and not protection against an
attacker with code execution on the host.** It raises the bar from
"read one table" to "compromise the running process".

### Why live execution is DEFERRED, not inline

`inbox/runner.py` keeps every network call outside its transaction. A
real swap is a quote, a build, a signature, a simulation, a broadcast
and up to 90 s of confirmation polling. Inline, that would pin one of
eight pooled connections for ninety seconds and outlive the 120 s inbox
lease, getting the observation reclaimed from under a worker that is
already broadcasting.

So a LIVE intent commits in `APPROVED` and `execution/worker.py` claims
it under its own generation-fenced lease (`0016`), reusing the inbox's
mechanism rather than inventing a second one. Paper stays inline —
pure computation, sub-millisecond, no network — and is untouched.

`execution_mode` is written at intent creation and never re-derived. An
intent approved under PAPER can therefore never be really executed after
someone flips a switch: the decision and the execution describe the same
system.

### The invariant that prevents a double buy

    CONFIRMED   the chain says it landed        -> position opened
    FAILED      the chain says it did not       -> no position, retryable
    UNKNOWN     we do not know                  -> no position, NOT retryable

A broadcast signature whose confirmation times out **may still land**.
`LiveAttempt.may_retry` is False the moment a signature exists, and
`UNKNOWN` appears in no branch of the claim query — verified by fault
injection, below. Doing nothing is the only safe default when the
alternative is possibly doing it twice.

The one deliberate exception to fencing: once a signature exists, the
intent's terminal state is written OUTSIDE the fence. A rollback cannot
un-send a transaction, so losing a lease must not lose the record that
we broadcast one.

### Caps that do not depend on the strategy

`sizing.py` bounds a position as a share of equity, computed from our
own accounting. `LIVE_MAX_NOTIONAL_SOL` (0.25) and
`LIVE_MAX_TRADES_PER_DAY` (20) are absolute and scale with nothing, so
an accounting bug cannot authorise a large trade. The on-chain balance
is read at execution time; `portfolio_state` is the right input for
sizing and the wrong input for "can this transaction pay".

### Mainnet needs two switches, deliberately

`EXECUTION_NETWORK=mainnet-beta` **and** `EXECUTION_ALLOW_MAINNET=true`,
plus `TRADING_ENABLED` and a wrapping key. One variable would mean a
typo or a copied `.env` moves real funds. Default is devnet.
`live_execution_supported()` is no longer a constant — it delegates to
`execution/network.execution_permitted()`, still exactly one function.

### Monitoring is no longer an analysis verdict

Both ingestion paths read
`MONITORING if analysis.trades_reconstructed else DISABLED`, and
`sync_subscriptions` only subscribes MONITORING. A wallet whose history
produced no reconstructable trade was therefore never watched again.
**Reproduced in production: `9WzDXwBbmkg8…`, 299 stored transactions, 0
reconstructed trades, sitting DISABLED.** Monitoring is forward-looking
and is now unconditional after successful ingestion; scorability remains
a separate axis on `derive_states`, and copy-worthiness is enforced at
the decision stage where it already was.

### P&L: two ledgers, never summed

`services/portfolio/pnl.py` returns paper and live separately with no
combined total anywhere in the response. A simulated fill paid no
slippage, no priority fee, and could not have failed.

`unrealized_pnl_sol` is NULL — not 0 — when open positions exist that
could not be priced, and `unmarked_positions` says how many were
excluded. A total that counts unpriceable positions as worthless
understates a portfolio exactly when its tokens are illiquid.

`execution/marker.py` marks open positions by quoting an **actual exit**
through the router, so the mark already includes price impact for our
size. Marks are reporting only: nothing in the decision path reads one,
so a marking failure cannot change what the system trades.

### Fault injection — 11 mutations

All caught after two test gaps were found and closed:

| Mutation | Result |
|---|---|
| UNKNOWN outcome becomes re-claimable | CAUGHT |
| paper / blocked-live intents claimable for real money | CAUGHT |
| retry allowed after a transaction was broadcast | CAUGHT |
| unconfirmed attempt allowed to open a position | CAUGHT |
| signing key leaks into the API representation | CAUGHT |
| identity row allowed to sign | CAUGHT |
| wrapping key stops being scrubbed | CAUGHT |
| encryption becomes optional | CAUGHT |
| monitoring gated on analysis again | CAUGHT |
| all-unmarked portfolio reports 0.0 instead of unknown | CAUGHT |
| balance check moved after submission | CAUGHT |

Two mutations SURVIVED on the first pass and are worth recording,
because both were defects in the TESTS rather than the code:

1. **hard notional cap removed** — the structural test matched
   `LIVE_MAX_NOTIONAL_SOL` anywhere in the source, and the mutation left
   the setting's name in the error message below the condition. Fixed by
   adding behavioural tests that call `execute_entry` and require an
   actual refusal.
2. **insufficient-balance check removed** — unreachable from a unit test
   because the caps refuse first. Fixed by stubbing `spendable_sol`.

A first attempt at a P&L mutation was semantically equivalent (unmarked
rows contribute 0 to a sum either way) and was replaced with one that
introduces the real defect.

### Test evidence

- **2036 passed** locally. 3 `test_gate_h_runner` failures are the
  documented environment case — they occur iff a `uvicorn app.main`
  process is running concurrently; one was running (PID 76182) and the
  failure text is the competing-process refusal itself.
- 19 new integration tests on the execution queue against real Postgres,
  including a 5-way concurrent claim race yielding exactly one winner.
- 24 unit tests on live-execution safety, 22 on key secrecy, 17 on P&L.
- Five database invariants verified directly against Postgres: the
  CHECK constraint, one-active-signer-per-network, cross-network
  coexistence, inactive signers freeing the slot, and duplicate source
  observations being rejected.
- Migration `0015`/`0016` verified standalone and via a
  downgrade/upgrade cycle.
- Frontend: `tsc --noEmit` clean, `next build` clean across 13 routes.

### DEVNET EVIDENCE — what a real chain confirmed

Run against **real devnet**, driving the production classes rather than
a reimplementation (`keyvault` -> `wallets.load_signing_keypair` ->
`DelegatedSigner.sign_transaction` -> `SolanaRpc.simulate`):

| Step | Result |
|---|---|
| devnet reachable (`getLatestBlockhash`) | PASS |
| signing wallet created, key encrypted at rest (`v1`) | PASS |
| unsigned VersionedTransaction built | PASS |
| **signed by `DelegatedSigner`; `verify_with_results()` all true** | PASS |
| **simulated on real devnet** | PASS — `err=AccountNotFound` |
| identity row refused signing | PASS — `SigningRefused` |
| devnet airdrop | **FAIL — faucet quota** |

`AccountNotFound` is the CORRECT rejection for an unfunded payer, and it
is meaningful evidence: the validator parsed our transaction, accepted
its structure and signature, and rejected it for the one reason that
actually applied. A malformed or badly-signed transaction fails
differently and earlier.

### NOT VERIFIED — stated plainly

- **No transaction has been BROADCAST to any chain.** Signing and
  simulation are proven on devnet; `sendTransaction` and confirmation
  are not, because the wallet could not be funded. Both faucets refused
  on quota, with the exact responses:
  - Helius devnet: `HTTP 403 -32403 "Rate limit exceeded. The devnet
    faucet has a limit of 1 SOL per project per day."`
  - Public devnet: `HTTP 429 "You've either reached your airdrop limit
    today or the airdrop faucet has run dry."`

  This is a faucet quota, not a code defect. Funding any devnet address
  from a browser faucet and re-running the smoke test completes the
  proof.
- **Jupiter routing is completely unexercised.** `jup.ag` does not
  resolve from this environment's DNS (`api.devnet.solana.com` and
  `*.helius-rpc.com` do), so quote and swap-build have never contacted
  the router. This is the single largest untested surface in the live
  path.
- The three real MONITORING wallets score 19.5, 52.1 and 0.0 — all below
  the 55 threshold for exposure — so with execution enabled they would
  still produce SKIPs. That is the strategy working as designed, not a
  defect, but it means enabling LIVE would not by itself produce trades.

---

## CURRENT BASELINE (2026-08-20)

| Fact | Value | Evidence |
|---|---|---|
| git HEAD | `a1a71c5` "provenance: make REAL_EXTERNAL structurally unforgeable" | `git rev-parse HEAD` |
| Uncommitted | see `git status --porcelain` — nothing committed this phase | `git status --porcelain` |
| Local regression | **1944 passed**, 230.75s. 3 `test_gate_h_runner` failures occur iff a `uvicorn app.main` process is running concurrently — proven by toggling (up: 3 failed/32 passed; down: 35 passed) | `./scripts/test-local.sh` |
| Repository migration head | `0017_intent_submitted_signature` | `alembic heads` |
| Local schema | at `0014`; `0014` verified standalone AND via downgrade/upgrade cycle | see below |
| **Remote schema (Supabase)** | **`0017_intent_submitted_signature`** | migrated 2026-08-21, verified post-hoc |
| Migrations pending remotely | **none** | `0015` + `0016` applied 2026-08-21 and verified post-hoc |

The previous entry in this file claimed 1349 tests and migrations
0001–0007. Both were stale; corrected above from direct measurement.

### Remote drift is a live P0

The running code assumes `(wallet_id, signature)` identity. The remote
database still enforces a **global** UNIQUE on `signature` and has
neither `uq_wallet_tx_wallet_signature` nor `uq_decisions_signal_id`.
Pointing current code at Supabase would reintroduce multi-wallet
attribution loss and would fail on `ON CONFLICT (wallet_id, signature)`.
No remote migration has been applied; none is authorized yet.

---

## DURABLE EVENT INBOX — MILESTONE 1 (schema and identity only)

**Status: schema complete and verified. NOT yet wired to the live path.**
No WebSocket event is routed through the inbox. P0-2, P0-3 and P0-4
remain **OPEN** — they close only when the behavioural crash, retry and
concurrency invariants are demonstrated in Milestones 2–5.

### Why it exists — reproduced, not theorised

| Defect | Behavioural evidence (2026-08-20) |
|---|---|
| **P0-2** event lost on transient failure | Handler raised; redelivery of the identical notification was **not** dispatched (`duplicate_notifications: 1`). Permanently consumed. |
| **P0-3** raw claim strands the event | Raw row present, no downstream: replay returns `stage=duplicate`, `signals=0`, `decisions=0`. Forever. |
| **P0-4** receiver serialized | 5 notifications × 300 ms handler = **1511 ms** wall clock; gaps 306/302/301/301 ms. Fully blocking. |

### Identity model — Option 2 (evidence table unchanged)

| Table | Identity | Role |
|---|---|---|
| `event_observations` | `(wallet_id, signature)` UNIQUE | processing lifecycle — the inbox |
| `processing_attempts` | `(observation_id, attempt_number)` UNIQUE | append-only forensic history |
| `wallet_transactions` | `(wallet_id, signature)` UNIQUE | canonical transaction evidence — **unchanged** |
| `observation_actions` | `(observation_id, instruction_index)` | **DEFERRED — P0-17 remains open** |

Options 1 and 3 (refactoring or retiring `wallet_transactions`) were
rejected: eight modules read it, and rewriting analytics, reconstruction,
eligibility, activity and price series is a different problem from the
event lifecycle.

**Not solved by this milestone:** one signature containing several
economically distinct actions still collapses into one row.
`instruction_index` exists and is populated in **0 of 2210** production
rows. Because actions will hang off `observation_id`, adding them later
is a pure addition — no second identity migration, no backfill.

### Fencing — `claim_generation`, not `claimed_by`

`FOR UPDATE SKIP LOCKED` prevents two workers *selecting* the same row.
It does nothing about a worker that stalls, loses its lease to a reclaim,
and resumes still believing it owns the event. Every ownership-sensitive
write will therefore carry `AND claim_generation = :generation`; a stale
worker's UPDATE matches zero rows and its transaction rolls back whole.
The column exists and defaults to 0. **The mechanism is not yet
implemented — that is Milestone 2.**

### Transaction boundaries — audited, not assumed

Verified against the current service layer:

- `create_signal`, `persist_decision`, `persist_risk_event`,
  `persist_trade_intent`, `mark_intent`, `submit_entry`, `submit_exit`
  all **receive the caller's `AsyncSession`; none commits or opens its
  own session**.
- **Zero network I/O** in the decision path (0 network references across
  `intelligence/pipeline.py`, `strategy/persistence.py`,
  `strategy/runtime.py`, `execution/paper.py`, `signal/service.py`).
- Paper execution is pure DB writes, therefore rollback-reversible.

So the planned boundary is achievable and the network sits outside it:

```
TXN A: fenced claim                                   -> commit
[no transaction]: provider fetch + parse              <- network here
TXN B: raw evidence + signal + decision + risk
       + intent + paper + attempt + COMPLETED         -> single commit
```

### Migration 0010 — verification evidence

Strictly additive: two new tables. No existing table altered, no column
dropped, no row rewritten. **No backfill** — an absent observation means
"predates the inbox", which is true.

| Check | Result |
|---|---|
| Migration alone creates the schema | 2 tables, 2 unique constraints, 6 indexes — verified after dropping tables and rewinding to `0009`, so `create_all` could not mask it |
| Downgrade | `0010 -> 0009` clean; `wallet_transactions`, `signals`, `decisions`, `pipeline_traces` all intact |
| Re-upgrade | clean |
| Model/migration parity | `event_observations` 23/23 columns, `processing_attempts` 14/14, no drift either direction |
| Behavioural tests | 9 passed (`tests/integration/test_inbox_identity.py`) |
| Mutation A — identity made signature-only | **2 tests failed** ✅ |
| Mutation B — attempt numbering made non-unique | **1 test failed** ✅ |

**0008 and 0009 must reach Supabase before 0010.** 0008 establishes the
evidence identity the inbox mirrors; applying the inbox onto a schema
where `signature` is still globally unique would leave two tables
disagreeing about what "the same event" is.

Rollback implication: dropping both tables loses processing history and
in-flight lifecycle state, but no evidence.

---

---

## WALLET PURGE / FORENSIC RETENTION — DECIDED (Option A)

Decided deliberately, NOT inherited from a foreign key.

| Operation | Evidence | Forensic inbox history | Reversible |
|---|---|---|---|
| `REMOVE_FROM_TRACKING` | **RETAINED** | **RETAINED** | yes |
| `PURGE_ALL_DATA` | destroyed | **destroyed** | no |

`PURGE_ALL_DATA` destroys `event_observations` and `processing_attempts`
for that wallet, along with trades, signals, decisions and score
snapshots. "Erase the wallet and everything referencing it" would be a
false promise if a per-wallet audit trail survived it, and retaining
attempt history keyed to a wallet that no longer exists creates exactly
the orphaned-personal-data problem an explicit purge exists to resolve.

Both tables are named in `CASCADING_TABLES` and `event_observations` is
counted by `_record_counts`, so the operator's deletion report states how
much forensic history it destroyed instead of silently omitting it.

**An operator who needs the history must export it BEFORE purging.**
Nothing reconstructs it afterwards.

---

## SCHEMA AUDIT — INBOX TABLES (2026-08-20)

| Finding | Decision |
|---|---|
| Model used Python-side `default=` only; a `create_all` database had **no server defaults** for `state`, `attempts`, `max_attempts`, `claim_generation`, `event_source`, while the migration set them | **Fixed.** Divergence meant raw-SQL inserts behaved differently in test than in production — and the claim algorithm is raw SQL. `server_default` added to the model so both paths agree. |
| No CHECK on `state` — any string insertable | **Database-enforced now.** An unrecognised state is neither claimable nor terminal, so a typo strands an event forever with nothing detecting it. `ck_event_obs_state_valid`. |
| Negative `attempts` / `max_attempts` / `claim_generation` possible | **Database-enforced now.** A negative generation could compare equal to a newer one and defeat the fence. `ck_event_obs_counters_sane`, `ck_attempt_numbers_sane`. |
| `id` has no server default (application-generated UUID) | **Intentionally application-enforced.** Matches every other table in the schema; changing it here alone would be the inconsistency. |
| FK `ON DELETE CASCADE` on both tables | **Intentional** — see the purge decision above. |
| Partial index predicates | Verified correct against `pg_indexes`. |

Migration `0010` was **amended** rather than superseded by an `0011`: it
has never been applied outside the disposable local test database
(remote is at `0007`), so there is no deployed schema to migrate from.

---

## DURABLE EVENT INBOX — MILESTONE 2 (claim, lease, fencing)

**IMPLEMENTED.** `backend/app/services/inbox/claim.py`.
**NOT wired to the live path** — no WebSocket event is routed through it.
**P0-2, P0-3, P0-4 remain OPEN.**

### Claim algorithm — one statement

Ownership transfer, generation increment and attempt allocation happen in
a single `UPDATE ... RETURNING`. There is no `SELECT attempts + 1`
anywhere: a separate read/write would let two workers read the same
number, and that number is what `uq_attempt_observation_number` relies on.

```
UPDATE event_observations SET
    state='PROCESSING', claim_generation=claim_generation+1,
    attempts=attempts+1, claimed_by=:worker, claimed_at=now(),
    heartbeat_at=now(), lease_expires_at=now()+:lease
WHERE id = (SELECT id FROM event_observations
             WHERE (state IN ('RECEIVED','RETRYABLE')
                    AND (next_attempt_at IS NULL OR next_attempt_at <= now()))
                OR (state='PROCESSING' AND lease_expires_at < now())
             ORDER BY detected_at FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING ...
```

Terminal states appear in no branch, so COMPLETED / FAILED / POISONED /
CANCELLED can never be claimed.

### Transitions implemented (Milestone 2 only)

| From | Precondition | Owner required | To | Generation | Attempt |
|---|---|---|---|---|---|
| `RECEIVED` | — | none | `PROCESSING` | +1 | +1 |
| `RETRYABLE` | `next_attempt_at <= now()` | none | `PROCESSING` | +1 | +1 |
| `PROCESSING` | `lease_expires_at < now()` | none (reclaim) | `PROCESSING` | +1 | +1, prior attempt closed `LEASE_EXPIRED` |
| `PROCESSING` | fence matches | **generation** | `COMPLETED` | unchanged | attempt `SUCCEEDED` |

`RETRYABLE`/`FAILED`/`POISONED` *entry* transitions belong to Milestone 3
and are deliberately not implemented.

### Fencing — where the fence is checked, and why stale work cannot commit

`claim_generation` increments on every claim. Every ownership-sensitive
write carries `AND claim_generation = :generation`:
`complete()` and `extend_lease()`.

`FOR UPDATE SKIP LOCKED` only stops two workers SELECTing one row at the
same instant. It does nothing about a worker that stalled, lost its lease
to a reclaim, and resumed — that worker's row lock died with its
transaction. Only the generation fence stops it.

The fence is **not a check bolted on at the end**. In Milestone 4 the
downstream writes and the fenced UPDATE live in ONE transaction, so
`rowcount == 0` means the caller rolls back and the stale worker's side
effects never commit. Proven now, ahead of that integration:
`test_stale_side_effects_roll_back_with_the_fence` writes a real
downstream row in the same transaction as the fence and asserts **zero
rows survive** — not merely that rowcount was 0.

### Heartbeat — IMPLEMENTED

`extend_lease()` is fenced and renews the lease. It is available but not
yet called on a timer, because nothing runs long enough to need one: the
default lease is 120s and the measured live pipeline is ~100 ms to 27 s.
**Known limitation:** a worker that stalls between 120 s and completion
is reclaimed, and its work is discarded by the fence rather than
finished. That is correct but wasteful, and if Milestone 4 shows p99
approaching the lease, a periodic heartbeat becomes required.

### Test evidence

| Run | Result |
|---|---|
| `tests/integration/test_inbox_claim.py` + `test_inbox_identity.py` | **26 passed** |
| Full regression | **1600 passed, 0 failed, 0 skipped, 153.89s, exit 0** |
| Migration `0010` standalone (tables dropped, rewound to `0009`) | 2 tables, 2 unique + 3 CHECK constraints, 6 indexes |
| CHECK enforcement | raw insert of `state='NONSENSE'` rejected by `ck_event_obs_state_valid` |

All concurrency tests use `asyncio.gather` over **separate AsyncSessions**
— no sequential calls pretending to be workers.

### Fault injection

| Mutation | Caught |
|---|---|
| Generation fence removed from `complete()` | **2 failed** ✅ |
| `FOR UPDATE SKIP LOCKED` removed | **3 failed** ✅ |
| Terminal states made claimable | **4 failed** ✅ |

---

---

## DURABLE EVENT INBOX — MILESTONE 3 (failure, retry, recovery)

**IMPLEMENTED** — `app/services/inbox/failure.py`, transitions in
`claim.py`, representative runner in `runner.py`.
**NOT wired to the live WebSocket path.**
**P0-2, P0-3, P0-4 remain OPEN.**

### Failure taxonomy — derived from real call sites

Taken from exception paths that exist in this repository:
`helius_provider` raises `HTTPStatusError` explicitly on 429 then calls
`raise_for_status()` (so 4xx and 5xx both surface as `HTTPStatusError`);
`get_transaction` returns `None` when Helius has not indexed the
transaction yet; `_parse_helius_transaction` raises `ValueError`/`KeyError`
on malformed payloads; the DB layer raises
`OperationalError`/`InterfaceError` on dropped connections.

| Class | Examples | Retry safe? | Budget | Terminal |
|---|---|---|---|---|
| **RETRYABLE** | `ConnectTimeout`, `ReadError`, `RemoteProtocolError`, HTTP 429, HTTP 5xx, `asyncio.TimeoutError`, `OperationalError`, `InterfaceError`, `ProviderLag` (fetch returned `None`) | yes — failure is about the moment | `max_attempts` (default 8) | POISONED on exhaustion |
| **PERMANENT** | HTTP 4xx except 429, `ValueError`/`KeyError`/`TypeError` (malformed), `IntegrityError`, declared `PermanentFailure` | no — the event itself cannot be processed | 1 | FAILED immediately |
| **UNKNOWN** | anything unrecognised | unproven | **3** (reduced) | POISONED on exhaustion |

**UNKNOWN policy, explicitly:** an unrecognised exception is NOT treated
as safely retryable. It gets a reduced budget and is recorded as
`error_class='UNCLASSIFIED_<Type>'`, so it is visibly undecided to an
operator. Treating it as permanent would discard real events on the
first unfamiliar exception; treating it as fully retryable would let an
unknown bug burn the whole budget while looking healthy.

`IntegrityError` is checked BEFORE the other SQLAlchemy classes and is
PERMANENT: a constraint rejected the data, and the same data will be
rejected again.

### Retry algorithm

Deterministic exponential backoff, `2 × 2^(attempt-1)`, capped at 300s:
**2, 4, 8, 16, 32, 64, 128, 256, 300…**. Never zero — a zero delay is a
hot loop. Jitter is a **parameter**, never an ambient `random()` call, so
tests assert exact values rather than ranges. `next_attempt_at` is a
persisted column; nothing about retry scheduling lives in memory.

### Attempt lifecycle (`processing_attempts.outcome`)

`SUCCEEDED` · `RETRY_SCHEDULED` · `FAILED` · `POISONED` · `LEASE_EXPIRED`.
Append-only; a row is opened at claim and closed once. Every attempt
records worker, generation, stage, error class, scrubbed detail.

### Transitions added in Milestone 3 (all fenced)

| From | Condition | To | Attempt outcome |
|---|---|---|---|
| `PROCESSING` | PERMANENT | `FAILED` | `FAILED` |
| `PROCESSING` | RETRYABLE/UNKNOWN, budget left | `RETRYABLE` + `next_attempt_at` | `RETRY_SCHEDULED` |
| `PROCESSING` | RETRYABLE/UNKNOWN, budget exhausted | `POISONED` | `POISONED` |
| any non-terminal | wallet removed | `CANCELLED` | — |

`cancel_for_wallet` is **not** generation-fenced, deliberately: removal
is an operator action and must take effect whichever generation holds
the row. The worker is still protected — `complete()` requires
`state='PROCESSING'`, so an in-flight claim finds its fenced completion
rejected and rolls back. Terminal rows are untouched: a COMPLETED
observation is history, not something to retract.

### Idempotency audit (before allowing retries)

| Table | Natural key | Constraint | Retry duplicates? |
|---|---|---|---|
| `signals` | `signal:{wallet}:{side}:{sig}` | UNIQUE | no — savepoint returns existing |
| `decisions` | `signal_id` | `uq_decisions_signal_id` (partial) | no |
| **`risk_events`** | **`decision_id`** | **`uq_risk_events_decision_id` — ADDED (0011)** | **was YES, now no** |
| `trade_intents` | `intent:{wallet}:{sig}:{side}` | UNIQUE | no |
| `paper_orders` | `paper:BUY:{wallet}:{sig}` | UNIQUE + ON CONFLICT | no |
| `paper_positions` | via `paper_orders` | indirect — position deleted when order conflicts | no |
| `pipeline_traces` | `correlation_id` | UNIQUE + ON CONFLICT | new row per attempt — **intended** |
| `wallet_transactions` | `(wallet_id, signature)` | UNIQUE + ON CONFLICT | no |

`risk_events` was the only downstream table with no idempotency key.
Retrying a pipeline that duplicates its own audit record is not a
correct retry, so the fix is inseparable from the milestone.

**Production evidence (re-verified 2026-08-20):** **1 duplicate
decision_id group**, two `RISK_APPROVED` rows written 2026-08-17
18:07:01 and 18:07:53 — 52 seconds apart. 59 risk events total, 0 with a
NULL decision_id. The duplication is not hypothetical.

**Correction to repository history:** migration `0011`'s docstring
originally claimed "0 decisions have more than one risk event". That
sentence was copied from revision `0009`'s pattern and asserted a check
that had not been run — the duplicate query was executed afterwards and
returned 1. The docstring has been corrected in place rather than
quietly deleted. The migration's runtime guard was always correct and is
unchanged.

Migration `0011` therefore **cannot apply to production as it stands**
and refuses at upgrade time. See the runbook below.

### Crash recovery — behaviourally proven

Worker claims → process vanishes → **no transition function runs** →
lease expires → fresh worker reclaims at generation 2 → completes. The
dead worker's attempt is recorded `LEASE_EXPIRED`, not left open.

Retry across restart: `engine.dispose()` drops every pooled connection;
`next_attempt_at` and state survive unchanged and a fresh worker
recovers. Recovery uses **no in-memory state**.

### Lease evidence (§H) — measured, not asserted

25 real attempts through `run_once` (claim → fetch → persist → fenced
complete):

| min | median | max | lease | max as % of lease |
|---|---|---|---|---|
| 78.8 ms | 82.0 ms | 97.4 ms | 120,000 ms | **0.081 %** |

**No path approaches the lease.** A continuous heartbeat scheduler is
therefore **DEFERRED, with evidence**. `extend_lease()` is IMPLEMENTED
and fenced, so adding a timer is a small change if Milestone 4's real
decision path moves p99 materially. **Limitation:** these durations use
a stub provider, so they exclude real Helius latency — the first live
run (measured at 27.1 s end to end) is the number that must be
re-checked before this conclusion is carried into production.

### Test evidence

| Run | Result |
|---|---|
| `tests/integration/test_inbox_retry.py` + `tests/unit/test_failure_taxonomy.py` | **38 passed, 0 warnings** |
| Full regression | **1638 passed, 0 failed, 0 skipped, 162.55s, exit 0** |
| Migration `0011` standalone (index dropped, rewound to `0010`) | partial unique index recreated |

### Fault injection

| Mutation | Caught |
|---|---|
| Generation fence removed from failure transitions | **3 failed** |
| Max-attempt enforcement removed | **2 failed** |
| Backoff eligibility defeated (hot loop) | **1 failed** |
| PERMANENT reclassified as RETRYABLE | **3 failed** |
| Terminal-state exclusion removed from cancellation | **1 failed** |

---

---

## RISK EVENT DOMAIN INVARIANT

**One Decision carries exactly ONE risk verdict.**

Established from code, not assumed:

- `persist_risk_event` (`app/services/strategy/persistence.py`) is the
  **only** writer of `risk_events` in the codebase.
- It emits exactly one `RISK_APPROVED` or `RISK_REJECTED` per decision.
- Consumers — the activity feed, portfolio daily counts, analytics —
  read events individually. None expects a set per decision.

`UNIQUE(decision_id)` is therefore the correct idempotency boundary, and
it is **partial** (`WHERE decision_id IS NOT NULL`) because the model
describes a broader table — "vetoes, limit breaches, alerts". A limit
breach or standing alert is not tied to one decision; those keep a NULL
`decision_id` and remain unconstrained. Only the decision-linked verdict
is made unique.

---

## RISK EVENT DUPLICATE REMEDIATION RUNBOOK

**Operator procedure. Nothing here is automated, and nothing here has
been run.** Migration `0011` will refuse to apply until step 5 returns
zero. This project deletes no production data on its own.

**1 — Find every duplicate group** (read-only)

```sql
SELECT decision_id, count(*) AS events
  FROM risk_events
 WHERE decision_id IS NOT NULL
 GROUP BY decision_id HAVING count(*) > 1
 ORDER BY events DESC;
```

**2 — Inspect the competing events** (read-only)

```sql
SELECT id, decision_id, event_type, severity, correlation_id,
       resolved, created_at, details
  FROM risk_events
 WHERE decision_id = '<DECISION_ID>'
 ORDER BY created_at;
```

**3 — Identify the canonical event, by explicit criteria in this order**

1. **Verdict agreement.** If both rows carry the same `event_type`, they
   are the same verdict recorded twice and either may be kept — prefer
   the earliest, which is the verdict the system acted on.
2. **Verdict disagreement** (`RISK_APPROVED` vs `RISK_REJECTED`): do NOT
   choose mechanically. Read the linked `decisions` row and any
   `trade_intents` / `paper_orders` sharing its `correlation_id` to
   establish which verdict the system actually acted on. That one is
   canonical; the other is the spurious retry.
3. **Correlation id present on one row only:** prefer the row carrying a
   `correlation_id`, since it is traceable to a pipeline run.

The known production case is category 1: both rows are `RISK_APPROVED`,
so the earliest (18:07:01) is canonical.

**4 — Archive before removing.** Preserve the evidence outside the
constraint rather than destroying it:

```sql
CREATE TABLE IF NOT EXISTS risk_events_archive
    (LIKE risk_events INCLUDING ALL);

BEGIN;
INSERT INTO risk_events_archive
SELECT * FROM risk_events WHERE id = '<NON_CANONICAL_ID>';

DELETE FROM risk_events WHERE id = '<NON_CANONICAL_ID>';
COMMIT;
```

One id at a time, named explicitly. No bulk predicate — a `DELETE`
whose `WHERE` clause selects "the newer of each pair" would remove rows
nobody inspected.

**5 — Verify zero groups remain**

```sql
SELECT count(*) FROM (
    SELECT decision_id FROM risk_events
     WHERE decision_id IS NOT NULL
     GROUP BY decision_id HAVING count(*) > 1) d;
-- must return 0
```

**6 — Only then apply migration `0011`.** It re-runs the same count and
refuses if anything remains, so step 5 failing is caught twice.

**7 — Verify the index exists afterwards**

```sql
SELECT indexdef FROM pg_indexes
 WHERE indexname = 'uq_risk_events_decision_id';
-- expect: CREATE UNIQUE INDEX ... ON public.risk_events
--         USING btree (decision_id) WHERE (decision_id IS NOT NULL)
```

**Status: DOCUMENTED, NOT EXECUTED.** No remote mutation is authorized.

---

---

## DURABLE EVENT INBOX — MILESTONE 4 (real pipeline integration)

**IMPLEMENTED and VERIFIED.** `app/services/inbox/runner.py`.
**P0-2 and P0-3: CLOSED** (see the evidence below).
**P0-4: OPEN** — the WebSocket receiver is still serialized and does not
route through the inbox. That is Milestone 5.

### Core invariant — VERIFIED

> No downstream side effect may commit unless the worker still owns the
> observation at the same `claim_generation` at commit time.

### Transaction boundaries — IMPLEMENTED

```
TXN A   claim ownership, generation, lease              COMMIT
---     provider fetch + parse + classify               NO transaction
TXN B   raw evidence, execution gate, signal, decision,
        risk event, trade intent, paper order,
        paper position, trace row, fenced completion    COMMIT or ROLLBACK
```

The fence is the **last statement inside TXN B**. Ordering is the whole
invariant: checking ownership in a separate transaction after committing
the side effects would prove nothing, because the stale rows would
already be durable.

The network is outside any transaction — holding one open across a
provider round trip is how a ~940ms link becomes lock contention — and
parse failures are classified PERMANENT, so they must not raise with a
transaction open.

**This is the real pipeline.** TXN B calls `_handle_source_buy` /
`_handle_source_sell`, the same functions the live path uses. Not a
miniature replacement.

### Session and commit audit (re-inspected, not inherited)

| Layer | Caller's session | Commits | Own session |
|---|---|---|---|
| `_handle_source_buy` / `_handle_source_sell` | yes | **no** | no |
| `create_signal`, `persist_decision`, `persist_risk_event`, `persist_trade_intent`, `mark_intent` | yes | no (savepoints only) | no |
| `paper_executor.submit_entry` / `submit_exit` | yes | no | no |
| `snapshot_for_wallet`, `portfolio_state` | yes | no | no |
| `persist_trace_in` (**new**) | yes | no | no |
| `_persist_trace` (legacy) | no | **yes** | **yes** |

`persist_trace_in` was added because the legacy `_persist_trace` opens
its own session and commits — correct for the legacy path, where the
trace must survive even when the pipeline raised, and wrong inside TXN B
where the trace is one of the effects that must roll back.

`classify_parsed` was extracted so the durable path classifies with the
SAME code as the legacy path; a second copy would be a second definition
of what a BUY is.

**No helper inside TXN B commits.** The legacy `handle_wallet_event`
still commits in stages and is untouched — it remains what the current
listener calls until Milestone 5.

### External / non-rollbackable side effects

| Effect | Class | Where |
|---|---|---|
| Provider `get_transaction` | external, read-only, idempotent | outside any transaction |
| All database writes | database-atomic | inside TXN B |
| Real blockchain submission | **does not exist** — no signer, LIVE structurally unreachable | n/a |
| Notifications / external APIs | **none in this path** | n/a |

Nothing non-idempotent and non-rollbackable sits inside TXN B. The only
external call is a read, and re-reading is free.

### End-to-end test evidence — 16 tests

| Test | Verified |
|---|---|
| 1 successful end-to-end | `stage_reached=paper_filled`; wallet_transactions, signals, decisions, risk_events, trade_intents, paper_orders, paper_positions and a trace row all committed under generation 1 |
| 2 fetch failure | zero downstream rows; RETRYABLE; attempt `stage=fetch` |
| 2b parse failure | PERMANENT, FAILED, `attempts=1`, zero rows |
| 3/4/5 failure mid-TXN-B | injected into the **real** `create_signal`; raw evidence written earlier in TXN B **did not survive** |
| **6 stale worker, full pipeline** | A ran the complete chain to `paper_filled`, fence rejected, **zero rows committed**, zero trace rows, B still authoritative at generation 2 |
| **6b stale race through `run_once`** | reclaim injected from inside the provider call; `run_once` returned STALE and committed nothing |
| 7 retry through real pipeline | exactly ONE of each downstream record after recovery; attempts `[RETRY_SCHEDULED, SUCCEEDED]` at generations 1 and 2 |
| 8 PAPER vs SHADOW vs OFF | SHADOW: signals/decisions yes, paper_orders/positions **0**. OFF: raw evidence retained, all six execution tables **0** |
| 9 multi-wallet same signature | each observation completed independently; both attributions retained |
| 10 cancellation race | cancelled mid-flight → fence rejected → zero rows |

### Fault injection

| Mutation | Caught |
|---|---|
| Fence moved OUT of TXN B (commit before ownership check) | **1 failed** — see the note below |
| Execution gate bypassed inside TXN B | **1 failed** |
| Raw insert conflict target un-scoped to `signature` | **3 failed** |

**A coverage gap this found, and how it was closed.** The first run of
the "fence outside TXN B" mutation was **NOT caught**: all 14 tests
passed. `TestStaleWorkerFullPipeline` hand-rolls TXN B to isolate the
mechanism, so it proved the pattern was correct without proving
`run_once` used it. `TestStaleRaceThroughRunOnce` was added to drive the
race through the real entry point — injecting the reclaim from inside
the provider call, the last moment before TXN B opens — and the mutation
is now caught. This is recorded because a mutation that survives is the
only reliable signal that a test suite is measuring the wrong thing.

### Lease evidence — MEASURED (30 samples, full pipeline to `paper_filled`)

| metric | total | TXN B |
|---|---|---|
| min | 150.1 ms | 109.9 ms |
| median | 157.0 ms | 117.2 ms |
| p95 | 206.7 ms | — |
| p99 | 261.2 ms | — |
| max | 230.8 ms | 182.6 ms |

Max is **0.192 %** of the 120 s lease. Heartbeat scheduling remains
**DEFERRED with evidence**; `extend_lease()` is implemented and fenced.

**Limitation, explicitly:** the provider is a stub (fetch = 0.0 ms), so
real Helius latency is excluded, and the local database is ~1 ms away
while Supabase is ~940 ms. The one real live run measured 27.1 s end to
end — 22.6 % of the lease. Neither figure approaches it, but the
production number must be re-measured before this conclusion is relied
on operationally.

---

---

## DURABLE EVENT INBOX — MILESTONE 5 (receiver decoupling)

**IMPLEMENTED and VERIFIED.** `app/services/inbox/receive.py`,
`app/services/inbox/worker.py`, rewiring in
`app/services/runtime/manager.py`.
**P0-4: CLOSED.**

### The receive invariant — VERIFIED

> An event is not accepted because it reached process memory. It is
> accepted when its `EventObservation` is durably committed.

### Old receiver path (measured, now replaced)

```
async for raw_msg in ws:
    await self._handle_message(msg)
        -> attribution -> in-memory dedup
        -> await handle_wallet_event(event)
               provider fetch -> parse -> signal -> decision
               -> risk -> intent -> paper execution -> trace
```

The receive loop awaited the entire pipeline. A handler exception was
caught and logged *after* the in-memory dedup had recorded the
signature, so a transient failure consumed the event permanently.

### New receiver path

```
async for raw_msg in ws:
    await self._handle_message(msg)
        -> attribution (unchanged) -> in-memory dedup (optimisation only)
        -> await receive_observation(event)
               resolve provenance by capability
               resolve wallet_id (active tracked wallets only)
               INSERT event_observations ON CONFLICT (wallet_id, signature)
               COMMIT
               return
--- later, independently ---
InboxWorker -> run_once -> TXN A claim -> fetch/parse -> TXN B pipeline + fence
```

The receiver performs **no provider call, no parsing, and no decision
path**. Verified behaviourally: after a notification, zero
`wallet_transactions` rows exist and the observation is `RECEIVED`.

### Worker architecture (Phase G) — Option A, dedicated loop

`app/services/worker/jobs.py` tracks jobs in a process-local `_running`
set — the exact durability problem the inbox exists to remove — and
there is no durable scheduler. `RuntimeServiceManager` already owns the
listener task, so the worker lives beside it under the same
startup/shutdown. One processing architecture, not two.

**Correctness does not depend on the worker existing.** Observations are
durable at receipt; with no worker running they stay `RECEIVED` and are
claimable later, by this process or another, after a restart. Verified.

Polling (1s idle) rather than an in-memory queue, deliberately: a queue
whose loss loses events would put the handoff back in process memory.

### Performance evidence — MEASURED

| Burst | Total | Median/event | Max/event |
|---|---|---|---|
| 5 | 131.4 ms | 26.01 ms | 27.33 ms |
| 10 | 268.9 ms | 26.49 ms | 29.01 ms |
| 25 | 658.6 ms | 26.17 ms | 28.55 ms |

**Per-event receive latency is flat at ~26 ms regardless of burst size,
and independent of pipeline duration.** Previously the receiver blocked
for the whole pipeline — measured at 150–230 ms per event for the real
pipeline (Milestone 4), and **27.1 s** for the one real live run. Under
the old design a single slow event stalled every event behind it; under
the new one it cannot.

Verified directly: with one observation held by a worker on a 2-second
provider, four further notifications were accepted in **under 1 second**
and all were durably persisted.

**Limitation:** ~26 ms is one round trip to the LOCAL database. Against
Supabase (~940 ms) the receive path will be slower, and the wallet-id
lookup is a second round trip that could be collapsed or cached. It is
not cached today because that would reintroduce process-local state at
the boundary; the trade-off is recorded, not hidden.

### Test evidence — 18 tests, real listener entry point

Driven through `BlockchainListener._handle_message` with Helius-shaped
`logsNotification` payloads, so attribution, provenance and the dedup
cache are the production ones.

| Test | Verified |
|---|---|
| 1 durable receipt | observation committed, slot carried, state `RECEIVED` |
| 1b provenance | stored as `REAL_EXTERNAL` — Gate H depends on this surviving |
| 1c no pipeline in receive path | zero `wallet_transactions` after receipt |
| 1d untracked wallet | refused, not stored |
| 2 duplicate notification | exactly one observation |
| 2b **database is the authority** | in-memory cache bypassed entirely; the DB collapses the duplicate |
| 3 same signature, two wallets | two observations, no contamination |
| 4 slow processing | 4 notifications accepted in <1s while one was held |
| 5 crash after receipt | `engine.dispose()`, fresh worker completes it |
| 6 failure before commit | real `IntegrityError`, **no observation exists**, nothing claimable |
| 7 burst 5/10/25 | no loss, no duplication, flat latency |
| 8 retry from received event | RETRYABLE → recovery → exactly one raw row |
| 9 stale worker | fence still rejects; zero evidence committed |
| worker loop | drains 3 observations to COMPLETED |
| no worker | observations stay `RECEIVED`, durable |
| manager wiring | the listener's handler **is** `receive_observation`, by identity |

### Fault injection

| Mutation | Caught |
|---|---|
| Acceptance returned without a durable commit | **7 failed** |
| Identity un-scoped to `signature` (multi-wallet loss) | **5 failed** |
| Manager rewired back to `handle_wallet_event` | **1 failed** — `TestManagerWiring` |

The third mutation is why `TestManagerWiring` exists: re-wiring
`on_event` silently reopens P0-4, and that must fail a test rather than
depend on a code review noticing.

### Reconnect / subscription (Phase H) — NO REGRESSION

Milestone 5 changed only the `on_event` handler. Subscribe/unsubscribe
semantics, unique request ids (P0-10), confirmation handling,
cancellation of in-flight subscribes (P0-6) and reconnect are untouched
and their tests remain green.

### Cursor / checkpoint boundary (Phase I) — P0-5 REMAINS OPEN

Inspected: `listener.py` and `manager.py` contain **no cursor,
checkpoint, `last_signature` or `before_signature` of any kind**. The
receiver advances nothing, so the ordering hazard "cursor advanced while
the observation was never durable" **cannot arise in this path**.

P0-5 is a different subsystem — `iter_wallet_history` in HISTORICAL
ingestion, where the pagination cursor is taken from the PARSED batch
and a page whose items all fail parsing is treated as exhaustion.
Milestone 5 does not touch it. **P0-5 remains OPEN.**

---

---

## MILESTONE 5.1 — DURABLE ACCEPTANCE BEFORE IN-MEMORY DEDUP

**IMPLEMENTED and VERIFIED.** Correction to the Milestone 5 listener.

### The corrected invariant

> Process-local deduplication may optimise successfully accepted
> observations, but must never suppress an observation whose durable
> acceptance failed.

### The defect

The listener inserted the key into `_seen_signatures` and incremented
`events_received` BEFORE dispatching to the handler. Once that handler
became `receive_observation` — the durable boundary — the sequence
became:

```
notification -> key cached -> commit FAILS -> exception logged
             -> redelivery -> suppressed by the cache
             -> event lost until eviction or restart
```

The event was gone while the health counter reported it as received.
This contradicted Milestone 5's own stated invariant that the cache is
only an optimisation.

### The correction

Attribution and the cache *check* are unchanged. The cache *write*, the
`events_received` increment and `last_event_at` now happen only AFTER
the handler returns successfully. On failure — an exception, or a
handler reporting `accepted=False` such as an untracked wallet —
**nothing is recorded**, so a redelivery reaches the durable boundary
again.

A DATABASE-confirmed duplicate (`ON CONFLICT`) is cached and counted as
`duplicate_notifications`, NOT as `events_received`. "Seen once, counted
once" therefore survives cache eviction and process restart rather than
depending on a bounded in-memory structure.

### `events_received` semantics — Option A, decided on consumers

**`events_received` counts NEW observations durably accepted by this
process.** Unchanged meaning; the ordering is what was wrong.

Option A (move the counter) was chosen over Option B (split into
`notifications_received` / `durably_accepted`) because of the actual
consumers, not naming preference:

- `scripts/gate_h_run.py:220` uses `if listener._events_received > 0:`
  as the **Gate H stop condition** — the run terminates the moment it
  increments, then verifies durable evidence. A counter that moved on a
  failed commit would stop the run and then find nothing to verify.
- The existing in-code comment already declared it "Gate H's headline
  number... notifications for wallets we actually subscribed to" — it
  already meant accepted evidence.
- 15+ existing assertions across `test_provenance_boundary.py` and
  `test_listener_reconnect.py` encode that meaning.

Splitting it would have silently changed Gate H's stop condition.

A NEW diagnostic counter `failed_acceptances` was added to `health()`
— additive, no existing semantics touched — so a broken acceptance path
is visible to an operator instead of only appearing in logs.

### Test evidence — 6 new tests (24 in the file)

| Test | Verified |
|---|---|
| 1 failed acceptance does not poison the cache | real `OperationalError` at COMMIT; no observation, key NOT cached |
| 1b/5 redelivery after failure succeeds | handler reached twice; exactly ONE durable observation |
| 2 metrics | `events_received == 0`, `failed_acceptances == 1`, `last_event_at` unmoved |
| 3 success then duplicate | one observation; cache optimises; count not inflated |
| 4 DB-confirmed duplicate after cache loss | cache cleared; boundary reached again; ONE observation; `events_received` still 1 |
| refusal without exception | untracked wallet not cached, not counted |

The failure is injected by substituting the module the receive boundary
resolves its session factory through, so `receive_observation` runs its
real code — wallet lookup, INSERT — and fails at a genuine COMMIT.

### Fault injection

| Mutation | Caught |
|---|---|
| `_seen_signatures` insertion moved back before durable acceptance | **3 failed** |
| `events_received` incremented before durable acceptance | **2 failed** |

---

---

## MILESTONE 6 — WALLET LIFECYCLE INTEGRITY

**IMPLEMENTED and VERIFIED. P0-8 CLOSED. P0-7 CLOSED.**

### P0-8 — removal cancels durable inbox work

Dropping a subscription only stops FUTURE notifications. Observations
already durable kept their claim eligibility, so a removed wallet could
still have work processed minutes later. `cancel_for_wallet` existed but
`lifecycle.py` never called it.

Now wired into **both** `REMOVE_FROM_TRACKING` and `PURGE_ALL_DATA`, in
this order:

```
unsubscribe    -> no NEW observations can arrive
cancel         -> queued and in-flight observations become terminal
deactivate     -> the wallet stops being tracked
```

Cancelling first would leave a window where the listener could deliver a
fresh observation into an inbox just cleared, and it would be claimable.

**No second mechanism and no separate race check.** `cancel_for_wallet`
moves rows to CANCELLED, and `complete()` requires `state='PROCESSING'`
— so a worker holding a claim finds its fenced completion rejected and
its whole TXN B rolls back. Verified through the real pipeline: worker A
ran to `paper_filled`, removal happened, and **zero** evidence and
**zero** signals committed.

Terminal rows are untouched: a COMPLETED observation is history, not
something removal retracts. Verified.

### P0-7 — Add Wallet now actually starts ingestion

**The domain model you asked for already existed.** `derive_states`
computes `monitoring` from the listener's REAL subscription set, with
four states — `CONNECTED`, `REQUESTED_NOT_CONFIRMED`,
`LISTENER_UNAVAILABLE`, `NOT_MONITORED`. Its docstring already said
"those two diverging is the exact bug this separation exists to
surface". Milestone 6 VERIFIED it behaviourally rather than rebuilding
it; no new status column and no migration were needed.

The real defect was narrower: `POST /api/wallets` set
`status=INGESTING` and **enqueued nothing**. The only
`background.add_task` lived in the separate `POST /{id}/ingest` route,
which the frontend never called — so an added wallet sat in INGESTING
forever. It now enqueues `run_wallet_pipeline_job`, and when no provider
key is configured it records `ERROR` with a reason instead of a label
for work that cannot run. `WalletResponse.ingestion_started` reports
what actually happened.

### NEW DEFECT FOUND AND FIXED — purge was broken (migration 0012)

Milestone 6's purge test runs the real pipeline before purging, and
purge **failed**:

```
update or delete on table "decisions" violates foreign key constraint
"risk_events_decision_id_fkey" on table "risk_events"
```

`decisions` cascades from `tracked_wallets`, but **three** tables
referenced `decisions` with `ON DELETE NO ACTION`: `risk_events`,
`paper_orders`, `user_positions`. So purging any wallet that produced a
risk verdict, a paper fill or a position failed partway through — after
the subscription was dropped and the inbox cancelled, leaving a
half-removed wallet.

**PRE-EXISTING**, never caught because no purge test had ever created a
risk event. `tests/integration/namespace.py` documents the same shape
and avoids it by deleting the USER (those tables cascade from `users`);
purge deletes the WALLET, which has no such path.

Migration `0012` changes all three to CASCADE — domain-correct under the
Option A purge contract already recorded above. `REMOVE_FROM_TRACKING`
is unaffected; it retains everything. No data is deleted BY the
revision.

### Inbox worker observability

`RuntimeServiceManager.worker_health()` and `runtime_health()` now
report real worker state, exposed as an `inbox_worker` component in
`GET /api/health/detailed`. Four operator-distinguishable states:

| Status | Meaning |
|---|---|
| `NOT_STARTED` | runtime never came up; observations wait |
| `STOPPED` | worker shut down; receiver still accepting, nothing processing |
| `RUNNING` | claiming and processing |
| `DEGRADED` | running, but failures outnumber completions |

Frontend: the Settings health panel already renders every key the API
returns, so the only change needed was a display label plus status
colours — `RUNNING` green, `NOT_STARTED`/`STOPPED` yellow, `DEGRADED`
red. Nothing fabricates success. Verified through the real ASGI app that
`/api/health/detailed` reports `running: false` when no worker exists,
and that the payload carries no credentials.

### Test evidence

| Run | Result |
|---|---|
| `test_wallet_lifecycle_integrity.py` + `test_monitoring_states.py` | **17 passed, 0 warnings** |
| Full regression | **1695 passed, 0 failed, 0 skipped, 137.41s, exit 0** |
| Migration `0012` standalone | all four FKs onto `decisions` CASCADE |

### Fault injection

| Mutation | Caught |
|---|---|
| `cancel_for_wallet` removed from lifecycle | **6 failed** |
| State fence dropped from `complete()` (cancelled rows completable) | **1 failed** |
| Absent worker reported as RUNNING | **2 failed** |
| Listener-down reported as CONNECTED | **2 failed** |

---

---

## MILESTONE 6 — CORRECTION PASS (independent review findings)

All five findings were **CONFIRMED** against the code before any change.
Baseline before: 1695 passed. After: **1722 passed**.

### Finding 1 — cancellation failure must fail closed. CONFIRMED, FIXED.

`_cancel_inbox_work` caught the exception, recorded a FAILED step and a
warning, and **returned 0** — and both callers ignored the return, so
removal deactivated the wallet and purge deleted it. The outcome was:
unsubscribe succeeded, cancellation failed, the wallet was removed, and
its observations stayed claimable. A removed wallet could keep producing
signals while the operator was told removal succeeded.

**Now:** `_cancel_inbox_work` returns `None` on failure and both callers
ABORT.

| Operation | On cancellation failure |
|---|---|
| `REMOVE_FROM_TRACKING` | aborts; `is_active` stays True; status unchanged; `result.ok = False` |
| `PURGE_ALL_DATA` | aborts; wallet NOT deleted; `result.ok = False` |

VERIFIED with a real `OperationalError` raised from the cancellation
path: wallet still active, wallet still present, `ok is False`, the
`cancel_inbox` step reports FAILED, a warning names the abort, and no
`deactivate` step is recorded.

### Finding 2 — unsubscribe must use ACTUAL runtime state. CONFIRMED, FIXED.

Both paths gated on `wallet.status == "MONITORING"`. A wallet whose row
said DISABLED while the listener still held the address was never
unsubscribed and kept delivering notifications after removal reported
success.

**Authority is now `listener.subscribed_wallets`.** The database status
is reported as diagnostics in the `inspect` step and decides nothing.

| DB status | Runtime holds | Behaviour |
|---|---|---|
| MONITORING | yes | unsubscribe |
| **not MONITORING** | **yes** | **unsubscribe** (previously skipped) |
| MONITORING | no | `NOT_APPLICABLE`, no failure invented |
| any | listener absent | `LISTENER_UNAVAILABLE`, removal proceeds |
| any | unsubscribe raises | removal ABORTS, wallet stays active |

If actual state cannot be read, the code assumes the listener MIGHT hold
the address and attempts the unsubscribe — failing toward doing the work.

One pre-existing test (`test_non_monitored_wallet_skips_unsubscribe`)
asserted `NOT_APPLICABLE` derived from the DB status. It now accepts the
more precise distinction: `LISTENER_UNAVAILABLE` means "no subscription
CAN exist"; `NOT_APPLICABLE` means "the listener is up and does not hold
it". Renamed and documented rather than deleted.

### Finding 3 — credential exposure in HTTP responses. CONFIRMED, FIXED.

`health.py` built the Redis component detail as:

```python
f"{type(e).__name__}: cannot reach {settings.REDIS_URL}"
```

`REDIS_URL` can carry `redis://user:password@host`, and Redis being
unreachable is the NORMAL state in this deployment — so the exposure
fired on **every health poll**. The structlog scrubber protects log
records; it does not touch a response body.

**Audit performed across the whole API surface.** Every site where a
settings value or exception text can reach a response:

| Site | Finding | Fix |
|---|---|---|
| `health.py:44` Redis detail | **RAW `REDIS_URL` in response** | `redact_url()` — keeps `scheme://host:port/path`, masks userinfo and every query value |
| `health.py` database detail | static string, no URL | none needed |
| `health.py` Helius | boolean presence only | none needed |
| `trading.py` × 3 `HTTPException(str(e))` | ours, but unscrubbed | `safe_error()` |
| `activity.py` `HTTPException(str(e))` | same | `safe_error()` |

VERIFIED with sentinels (`REDIS_SECRET_SENTINEL`,
`DATABASE_SECRET_SENTINEL`, `PROVIDER_SECRET_SENTINEL`) asserted against
raw response text, plus a structural check that **no** userinfo-bearing
URL (`scheme://x:y@host`) appears anywhere in the payload. A separate
test proves redaction did not destroy the diagnostic: the host and port
are still present.

### Finding 4 — migration 0012 must fail loudly. CONFIRMED, FIXED.

`if rule is None: continue` silently skipped a missing constraint.
Demonstrated: with the migration mutated to skip, `alembic upgrade head`
reported SUCCESS while only **3 of 4** FKs were CASCADE — certifying
purge safety it never checked.

**Now raises** with an explicit message naming the constraint and the
likely causes (drift, wrong database, unexpected revision). Downgrade
stays tolerant: an already-absent constraint is the state downgrade is
heading toward, not evidence of drift.

Proven by dropping `risk_events_decision_id_fkey` and running the
migration — it raised.

**Post-migration metadata verified directly, not by exit code:**

| Table | Constraint | ON DELETE |
|---|---|---|
| `risk_events` | `risk_events_decision_id_fkey` | CASCADE |
| `paper_orders` | `paper_orders_decision_id_fkey` | CASCADE |
| `user_positions` | `user_positions_decision_id_fkey` | CASCADE |
| `trade_intents` | `trade_intents_decision_id_fkey` | CASCADE |

A new `test_purge_schema_invariant.py` asserts this against live
`pg_constraint` metadata every run, including a check that **no future
table** references `decisions` without CASCADE.

### Finding 5 — P0-7 durability. CONFIRMED as a LIMITATION.

**IMPLEMENTED:** `POST /api/wallets` schedules
`run_wallet_pipeline_job`; with no provider key the wallet is recorded
ERROR with a reason instead of a false INGESTING label;
`ingestion_started` reports what happened.

**VERIFIED:** the job is enqueued; the no-key path is honest.

**LIMITATION — not durable.** `BackgroundTasks` is an in-memory list
Starlette drains after the response, and `jobs._running` is a
process-local dict. If the process dies between the HTTP response and
the task starting, **ingestion never runs and nothing durable records
that it was scheduled**. The durable inbox covers LIVE events; it does
not cover historical ingestion.

**DEFERRED:** durable historical-ingestion jobs. Pinned by
`tests/unit/test_job_durability_limits.py`, which fails if job state ever
becomes durable so this documentation is revisited rather than left
stale.

**P0-7 is therefore CLOSED for the reported defect and carries a
documented durability limitation.**

### Finding 6 — stale-worker race re-verified

Re-run through the REAL pipeline after the lifecycle changes, not a
helper-level substitute: worker A claims, removal cancels, worker A runs
`run_pipeline_in_transaction` to `paper_filled`, the fenced completion
is rejected, and **zero evidence and zero signals commit**.

### Frontend re-verification

`tsc --noEmit` exit 0. The Settings panel renders every component the API
returns and falls back to the raw key for unknown ones
(`HEALTH_LABELS[key] ?? key`), so it degrades safely. Status colours:
`RUNNING` green, `NOT_STARTED`/`STOPPED` yellow, `DEGRADED` red — none
reads as healthy. No credentials rendered (the payload no longer
contains any).

### Fault injection — all five caught

| Mutation | Caught |
|---|---|
| Lifecycle abort after cancellation failure removed | **3 failed** |
| DB-status-only unsubscribe gating restored | **2 failed** |
| Raw `REDIS_URL` exposure restored | **3 failed** |
| Migration silently skips a required constraint | **3 failed** (incl. the real purge) |
| Completion fence broken | **2 failed** |

One mutation initially SURVIVED and is recorded rather than hidden:
reverting only the MODEL's `risk_events` FK was repaired by migration
0012 at reset, which is the migration doing its job. Re-run with both the
model and the migration mutated — the production shape, where
`create_all` never runs — it was caught.

---

---

## P0-7 — REOPENED (durable historical ingestion)

**STATUS: REOPENED. NOT CLOSED.** My earlier report claimed P0-7 closed;
that was wrong. The creation path was fixed, the reactivation branch was
never checked, and my own test only covered creation.

### The defect, REPRODUCED through the real API

`tests/integration/test_ingestion_lifecycle_audit.py` — 5 failures, and
they are **failing by design** until the lifecycle is corrected:

1. Re-adding a removed wallet schedules **no** ingestion.
2. The response reports `ingestion_started=None` while `status='INGESTING'`.
3. Reactivation with **no provider key** still labels the wallet INGESTING.
4. The database says INGESTING with nothing scheduled.
5. Nothing in the ingestion module consults `is_cancelled()`.

### P0-8 is now SPLIT

| Concern | Status |
|---|---|
| Live inbox cancellation | **CLOSED** — proven through the real pipeline |
| Historical ingestion cancellation | **OPEN** — `request_cancel()` writes to `_cancelled`; `is_cancelled()` is called from nowhere |

### Actual state machine before this work

| Transition | Durable proof work exists | Survives crash | Rediscoverable |
|---|---|---|---|
| `POST /wallets` (new) | none — in-memory task list | no | no |
| `POST /wallets` (reactivation) | **nothing scheduled at all** | n/a | no |
| `POST /{id}/ingest` | none until the job starts | no | no |
| Job running | `SystemEvent(INGEST_STARTED)`, written AFTER start | yes | partially |
| Pagination | **`ingestion_cursor`** | **yes** | yes |
| Completion | `history_ingested`, `last_ingestion_at` | yes | yes |

`wallet.status = INGESTING` is assigned optimistically and is not derived
from reality: `derive_states` maps it through `job_status()`, which reads
the process-local `_running` and returns `None` after any restart.

### Architecture decision — evidence, not preference

**Rejected Option A (patch reactivation only):** leaves Scenarios 1, 8
and 9 failing by construction. The durable inbox exists because
process-local queues lose work.

**Rejected literal Option C (reuse `event_observations`):** of its 23
columns, **7 are observation-specific** (`signature`, `slot`,
`subscription_id`, `raw_notification`, `event_source`, `wallet_address`,
`detected_at`) and meaningless for an ingestion job. Reuse would need a
synthetic signature — the identity conflation Milestones 1–4 removed.

**Chosen: a purpose-built `ingestion_jobs` table sharing the lifecycle
SEMANTICS.** Evidence it is one architecture, not two: **16 of those 23
columns are already generic lifecycle**.

**Constraint 1 honoured.** No table name is passed through dynamic SQL.
`app/services/lifecycle/states.py` holds shared vocabulary, terminal and
claimable sets, the transition table and the CHECK-constraint SQL — pure
data and pure functions, **no SQL and no table names**. Each resource
keeps its own literal statements. A whitelisted generic claim function
would be injection-safe but not *correct*: the reader could not see
which table a statement touches.

### Two authorities, deliberately separate (Constraint 2)

| Concern | Authority |
|---|---|
| Job lifecycle — requested, claimed, attempted, retried, cancelled, finished | `ingestion_jobs` |
| Ingestion progress / checkpoint | **`tracked_wallets.ingestion_cursor`** — unchanged |

The cursor is already durable and resumable; moving it would create two
cursor sources with no correctness gain. Crash recovery reads the job row
for "work is owed" and the cursor for "resume here" — they cannot
disagree about progress because only one records it.

### Migration 0013 — IMPLEMENTED and VERIFIED

Strictly additive, one table, no backfill. Fails loudly if
`tracked_wallets` is absent.

| Check | Result |
|---|---|
| Upgrade from the ACTUAL head `0012` (not `create_all`) | 1 table, 2 CHECK constraints, 4 indexes |
| Downgrade | `ingestion_jobs` dropped; `tracked_wallets` and `wallet_transactions` intact |
| Re-upgrade | clean |
| **Concurrency (Constraint 4)** | **3 concurrent independent sessions → 1 created, 2 rejected by PostgreSQL** |
| Terminal jobs do not block a new run | after COMPLETED, a new job was created; 2 rows total (history + new) |

The concurrency authority is a PARTIAL unique index over
`('PENDING','PROCESSING','RETRYABLE')` — no SELECT-then-INSERT, no Python
lock, survives two API instances.

### What remains OPEN for P0-7

**IMPLEMENTED + VERIFIED:** shared lifecycle semantics; `IngestionJob`
model; migration 0013; concurrency and terminal-history behaviour.

**NOT IMPLEMENTED:** the authoritative `request_ingestion` service
(Phase C); the worker adapter (Phase D); durable cancellation replacing
`_cancelled` (Phase E); API/UI state surfacing (Constraint 3); the
20-scenario test matrix (Phase F); the 8 mutations (Phase G).

The reported defect is therefore **still live**: the reactivation branch
has not yet been changed, which is why the audit tests still fail.

### API contract audit (Constraint 3) — finding

`ingestion_started` has **no frontend consumer**. It is referenced only
in `wallets.py` and in tests I wrote. It also name-collides with the
pre-existing `tracked_wallets.ingestion_started_at` column, which means
something different ("when ingestion actually began").

So there is **no backward-compatibility constraint** from real clients,
and it should be replaced with precise fields rather than redefined as
"a job row exists". The UI renders `states.ingestion` through
`StateChip`, which falls back safely for unknown values — new states can
be added without breaking it.

---

---

## P0-7 — CLOSED (durable historical ingestion)

**IMPLEMENTED and VERIFIED.** The five audit tests that were failing by
design now pass through real implementation, and the full regression is
green: **1747 passed, 0 failed**.

### Architecture

```
request_ingestion()            ONE authoritative entry point
        |                      creation | reactivation | POST /{id}/ingest
        v
ingestion_jobs                 durable: requested, claimed, attempts,
                               lease, generation, cancellation, terminal
        v
IngestionWorker.run_ingestion_once()
        |
   TXN A  claim + generation + lease            COMMIT
   ---    ingest + analyse (long, chunked,      cursor persisted per page
          cancellation checkpoint per page)
   TXN B  fenced terminal transition            COMMIT or ROLLBACK
```

`BackgroundTasks` and `jobs._running` are **no longer authoritative for
anything**. The reactivation branch no longer has its own scheduling
logic — it calls the same service as creation.

### Constraint 1 honoured — no generic table-name SQL

`app/services/lifecycle/states.py` holds the shared vocabulary,
terminal/claimable sets, transition table and CHECK SQL as **pure data
and pure functions — no SQL, no table names**. `inbox/claim.py` and
`ingestion/queue.py` each keep their own literal statements.

### Two authorities

| Concern | Authority |
|---|---|
| Job lifecycle | `ingestion_jobs` |
| Pagination progress | `tracked_wallets.ingestion_cursor` — **unmoved** |

### Retry parameters differ from the inbox, deliberately

| | Inbox | Ingestion |
|---|---|---|
| Lease | 120 s | **900 s** |
| Max attempts | 8 | **5** |
| Heartbeat | implemented, not scheduled | **scheduled, every 60 s** |

Ingestion is minutes of paginated work rather than one fetch, so it
needs a longer lease and an active heartbeat; and an attempt resumes
from the cursor rather than restarting, so repeated failure means
something is genuinely wrong. The failure TAXONOMY is shared unchanged.

### STATED LIMITATION — ingestion is not one transaction

The event pipeline's TXN B is atomic. Ingestion's cannot be: it is
thousands of rows across many pages, and holding one transaction open
across that would be worse than the crash window it closes.

**Therefore: ingestion evidence written before a cancellation is KEPT.**
It is real chain data, correctly attributed, and discarding it would mean
re-fetching thousands of rows for nothing. What cancellation guarantees
is that the JOB cannot reach COMPLETED and the wallet cannot be marked
analysed by a worker that no longer owns it. This is stated rather than
claimed as atomicity that does not exist.

### Capability decoupling (§10)

`startup()` used to `return` when no provider key was configured, which
stopped the InboxWorker too — coupling "listener unavailable" to
"durable work architecture unavailable". Both durable workers now start
**first and unconditionally**. A queued job with no provider reports
`ingestion_worker: DEGRADED` and is retained; it does not disappear or
fake completion. VERIFIED.

### API contract

`ingestion_started` is retained (additive, no frontend consumer existed)
and now means "a durable job exists that is owed work". Added:
`ingestion_job_created`, `ingestion_request` (CREATED / ALREADY_ACTIVE /
NOT_ELIGIBLE) and `ingestion_state` (NO_JOB / PENDING / PROCESSING /
RETRYABLE / COMPLETED / FAILED / POISONED / CANCELLED).

### Test evidence

| Run | Result |
|---|---|
| `test_ingestion_durability.py` | **18 passed** |
| `test_ingestion_lifecycle_audit.py` | **7 passed** (was 5 failing by design) |
| Full regression | **1747 passed, 0 failed, 149.95s, exit 0** |
| Migration 0013 from real head `0012` | 1 table, 2 CHECKs, 4 indexes |
| Downgrade / re-upgrade | clean; evidence tables intact |
| **Concurrency** | 3 concurrent sessions → 1 created, 2 rejected by PostgreSQL |
| Terminal job allows a new run | 2 rows: history + new |
| Frontend `tsc --noEmit` | exit 0 |

### Fault injection

| Mutation | Caught |
|---|---|
| Generation fence removed from completion | **1 failed** |
| Max-attempt enforcement removed | **1 failed** |
| Cancellation made advisory (state fence dropped) | **1 failed** |
| Durable uniqueness guard removed | **2 failed** |

### P0-8 split — both halves now CLOSED

| Concern | Status |
|---|---|
| Live inbox cancellation | CLOSED (Milestone 6) |
| Historical ingestion cancellation | **CLOSED** — `cancel_jobs_for_wallet` is durable, wired into removal and purge, and the stale-worker race is proven through the real fence |

### Residual risk (P0-18 still OPEN)

The ingestion route remains unauthenticated. The partial unique index
prevents duplicate ACTIVE work per wallet, so repeated requests for one
wallet cannot amplify — but an unauthenticated caller can still target
many distinct wallets. **This work does not close P0-18 and does not
widen it.**

---

---

## P0-7 INTEGRITY PASS — the previous closure was PREMATURE

An independent review found five real contradictions in the "P0-7
CLOSED" claim. **All five were CONFIRMED.** Baseline 1747 → **1774**.

### The claim that was false

I reported "BackgroundTasks and jobs._running are no longer
authoritative for anything." Four correctness paths still read the
process-local registry.

| # | Finding | Verdict | Root cause | Fix |
|---|---|---|---|---|
| A | `_states_for()` derived wallet/UI ingestion state from `jobs.job_status()` | **CONFIRMED** | `derive_states` consumed it at status.py:117/119; a restart made a durable PENDING job vanish from the API, and two instances disagreed | `_durable_job_states()` reads `ingestion_jobs` |
| B | `GET /{id}/job` returned `jobs.job_status(...) or "IDLE"` | **CONFIRMED** | same registry | returns durable state + job_id, attempts, next_attempt_at, terminal_reason, safe last_error |
| C | `_stop_ingestion()` called `jobs.request_cancel()` | **CONFIRMED** | wrote to a set `is_cancelled()` never read from the ingestion path; reported "CANCEL_REQUESTED" while cancelling nothing | replaced by `_cancel_historical_ingestion()`; 81 dead lines removed |
| D | One step cancelled two work classes, reported as `cancel_inbox` | **CONFIRMED** | misleading operational evidence | split into `cancel_live_observations` and `cancel_historical_ingestion`, each fail-closed and named |
| PART 2 | "per-page checkpoint durability" | **CONFIRMED FALSE** | `_record_progress` called `db.flush()`, and `ingest_wallet_history` contained **zero commits** — the whole ingestion was one transaction the worker committed at the end. A real crash lost every page | `await db.commit()` per page |
| PART 4 | provider capability | **CONFIRMED** | `HeliusProvider.__init__` raises `ValueError` with no key → classified PERMANENT → jobs **FAILED on first claim**, unrecoverable | capability checked BEFORE claiming; jobs stay PENDING, 0 attempts burned |

### Why my earlier checkpoint test passed while the claim was false

The provider exception was caught INSIDE `ingest_wallet_history`, so the
worker still reached its final commit and the cursor persisted. The test
proved "an internally-handled error preserves the cursor", not "a crash
does". The new test kills the session and disposes the engine, so
nothing uncommitted can survive.

### Transaction map (actual)

```
request      BEGIN insert job (savepoint; unique index decides) COMMIT
claim        BEGIN fenced UPDATE ... RETURNING                  COMMIT
page N       rows inserted -> on_page -> cursor set             COMMIT   <-- per page
analysis     BEGIN analyze + wallet.status + fenced complete    COMMIT or ROLLBACK
failure      BEGIN fenced transition                            COMMIT
cancellation BEGIN state -> CANCELLED (not generation-fenced)   COMMIT
```

The per-page commit lands AFTER the page's rows are in the session
(`iter_wallet_history` calls `on_page` after the consumer has processed
it), so rows and the cursor describing them commit together. Committing
the cursor first would record progress past rows never written.

### LIMITATION (unchanged, restated)

Ingestion is NOT one transaction. Evidence written before a cancellation
is **KEPT** — real chain data, correctly attributed. Cancellation
guarantees the job cannot reach COMPLETED and the wallet cannot be
marked analysed by a worker that lost ownership.

### Fault injection — 9 mutations, all caught

| Mutation | Caught |
|---|---|
| MUT-1 process-local `job_status` as wallet-state authority | 4 failed |
| MUT-2 process-local cancellation only | 4 failed |
| MUT-3 per-page commit → flush | 1 failed |
| MUT-4 generation fence removed from completion | 1 failed |
| MUT-5 fence removed from failure transition | 1 failed |
| MUT-6 cancellation advisory | 1 failed |
| MUT-7 partial unique index removed | 2 failed |
| MUT-8 secret persisted into `last_error` | 1 failed |
| MUT-9 `/job` reads the old registry | 1 failed |

### Remaining process-local code — category B, non-authoritative

`jobs._running` / `_cancelled` / `job_status` / `request_cancel` /
`is_cancelled` remain in `app/services/worker/jobs.py` only, used by
backtest jobs. **No ingestion correctness, API, UI, lifecycle,
scheduling, cancellation or recovery path reads them.** Enforced two
ways: behavioural tests poison `jobs._running` with a contradictory
value and require the durable answer, and
`tests/unit/test_no_process_local_ingestion.py` fails if any of five
correctness modules references them.

### Verification

| Check | Result |
|---|---|
| Full regression | **1774 passed, 0 failed, 2 warnings, 217.65s, exit 0** |
| Migration 0013 from real head `0012` | FK CASCADE, 2 CHECKs, partial UNIQUE `uq_ingestion_jobs_active_wallet`, 3 indexes |
| Model/migration parity | 20/20 columns, no drift |
| Frontend `tsc --noEmit` | clean (it caught a duplicate key I introduced) |
| FK race | wallet deleted under a claimed worker → fenced completion refused, no orphan rows |

---

---

## SYSTEM INTEGRITY & PRODUCTION HARDENING PASS

### Phase A — archive integrity. **Finding REJECTED as a generator defect; REAL gap found elsewhere.**

A reviewer received an archive containing a real root `.env`.

**Measured, not assumed:**

| Fact | Value |
|---|---|
| Canonical archive (`make-archive.sh`) | **245 members, 588K**, `.env.example` only, 0 runtime-tree members |
| Working directory | **44,173 files**, of which **43,904** are `node_modules`/`venv`/`.next`/`__pycache__` |
| `.env` | **UNTRACKED** — `git archive HEAD` structurally cannot include it |

**The generator is not broken and the scanner does not miss this case.**
The received artifact was a working-directory ZIP, produced outside the
canonical process.

**The real gap:** verification lived INSIDE the generator, so an artifact
produced any other way could be distributed with nothing able to refuse
it. **IMPLEMENTED:** `scripts/verify_archive.py` gates ANY archive —
path policy (`.env*`, credential files), hygiene policy (runtime trees),
and content **delegated** to the existing hardened scanner.

**A first attempt at this was WRONG and is recorded:** I re-implemented
content scanning and it produced **25 false positives** on a known-clean
archive (local dev defaults in `docker-compose.yml`, test fixtures). A
gate that cries wolf gets switched off. Content detection now has one
definition.

**A second attempt was also WRONG:** I called the verifier from inside
`make-archive.sh`, which **bypassed two existing hardening measures** —
the validated absolute venv interpreter and the `git show HEAD:`
scanner extraction — and broke
`test_a_clean_archive_still_succeeds_under_a_hostile_path`. Removed;
`make-archive.sh`'s inline `FORBIDDEN_PATHS` already covers hygiene by
stronger means. The rationale is recorded in the script so it is not
re-added.

**VERIFIED:** 14 artifact-gate tests build the REAL archive with the
REAL script and gate the bytes. MUT-A1 (.env injected), MUT-A2 (secret
under an innocent filename), MUT-A3 (node_modules) all caught, plus
virtualenv, PEM, unreadable/empty archive, and a test that the gate
never prints the credential it refused.

**CREDENTIAL ROTATION: NOT PERFORMED.** The `.env` values that reached a
distributed archive should be treated as exposed and **rotated by the
operator**: database password, Supabase anon key, Helius API key. No
rotation has occurred and none is claimed.

### Phase B — exception-to-sink boundary. **CONFIRMED.**

Two paths persisted RAW exception text into `SystemEvent`, which the
activity API serves. `SystemEvent` rows are outside the structlog
scrubber's reach — that processor protects log records, not database
columns.

| Sink | Was | Now |
|---|---|---|
| `ingest.py` SystemEvent.message | `f"…: {e}"` | `safe_error(e)` |
| `worker/jobs.py` message + details | `f"…: {e}"`, `str(e)` | `safe_error(e)` |

**VERIFIED** with a realistic credentialled `httpx.HTTPStatusError`
against every sink by name: SystemEvent message/details,
`last_ingestion_error`, `ingestion_jobs.last_error`/`terminal_reason`,
`/api/activity`, `/api/health/detailed`, `/api/wallets/{id}/job`.
Diagnostics survive: the exception type and host remain.

### Phase C — failure taxonomy. **CONFIRMED, and it explains a surviving mutation.**

**MUT-B3 initially SURVIVED.** Investigating it exposed the Phase C
defect rather than a weak test.

`ingest_wallet_history` catches provider errors and records SCRUBBED
TEXT; the worker then synthesised
`RuntimeError("Ingestion reported errors: …")` from those strings. So:

```
httpx.ConnectTimeout   -> RETRYABLE, budget 5   (correct)
wrapped RuntimeError   -> UNKNOWN,   budget 3   (destroyed)
```

A transient provider failure got the reduced UNKNOWN budget and was
labelled `UNCLASSIFIED_RuntimeError`. It also meant the sentinel never
reached `record_job_failure`, which is why MUT-B3 survived.

**IMPLEMENTED:** `IngestionResult.failure` carries the ORIGINAL
exception; the worker re-raises it. **VERIFIED:** transient stays
RETRYABLE with `TRANSPORT_ConnectTimeout` and budget 5; 429 stays
`HTTP_RATE_LIMITED`; malformed is PERMANENT after 1 attempt; retry
succeeds when the fault clears. **MUT-C1 now caught by 4 tests, and
MUT-B3 by 2.**

### Test-suite state

| Run | Result |
|---|---|
| Full regression | **1798 passed**, 3 failed — see below |
| Warnings | **2**, both pre-existing (`test_execution_gate` asyncio marks). The 3 I introduced were removed by moving pure tests to unit modules. |

**The 3 failures are ENVIRONMENTAL, not defects.** A `uvicorn app.main`
process (PID 77913, started 19:11) is listening on :8000. `gate_h_run.py`'s
competing-listener preflight fires BEFORE the target checks, so
`test_no_experiment_configured_refuses`, `test_target_mismatch_refuses`
and `test_two_targets_refuse` never reach their expected message. The
preflight is behaving correctly. These same tests passed earlier in this
session (1774 passed) when no server was running. **I did not stop the
operator's process.**

`test_sigkill_leaves_recoverable_state_and_is_reclaimed` flaked once
under full-suite load and **passes in isolation (37.5s)** — a
pre-existing timing-sensitive subprocess test, unchanged by this pass.

### LIMITATION (unchanged)

Ingestion is not one transaction. Evidence committed before a
cancellation is KEPT. Cancellation guarantees the job cannot reach
COMPLETED and the wallet cannot be marked analysed by a worker that lost
ownership.

---

## COPY-TRADING CORE — SIZING, SCOPE, MONITORING (2026-08-20)

Product phase, not a research phase. The target is the vertical slice:
add wallet -> monitor -> detect BUY -> decide -> size -> record. Items
1-3 and 5 of the agreed plan plus the approved liquidity policy.

**Local regression: 1880 passed, 0 failed, 228.13s, exit 0.** Baseline
before this work was 1798 passed / 3 failed; those three were
`test_gate_h_runner.py` refusing while a developer `uvicorn app.main`
held port 8000, not a code defect.

### P0-19 — MONITORING wallets were never subscribed. CLOSED.

`sync_subscriptions()` was correct and was called **once**, from
`RuntimeServiceManager.startup()`. Both ingestion paths set
`wallet.status = MONITORING` on completion — `ingestion/worker.py:195`
and `worker/jobs.py:128` — and **neither subscribed**. A wallet added
while the process was running was therefore never monitored until the
next restart, while the database, the API and the UI all said
MONITORING. The frontend already had a name for the drift:
`REQUESTED_NOT_CONFIRMED`.

`services/runtime/reconciler.py` converges live subscriptions on
committed database state, on a nudge or a 30s timeout. The nudge is
latency only — a lost signal costs seconds, never correctness — which is
the same rule the inbox worker follows.

The subscribe call is deliberately NOT inside TXN B. Subscribing is an
unrollbackable socket effect; a rolled-back status change must not be
able to leave a live subscription behind. `request_reconcile()` fires
after the commit, outside the session.

| Mutation | Result |
|---|---|
| Reconciler not started in `startup()` (the original bug) | **1 failed** |
| `reconcile_once` made a no-op | **7 failed** |
| Nudge moved inside the session block, before commit | **1 failed** |

The third mutation initially SURVIVED. The test compared
`source.index("await db.commit()")` against the nudge position, and
`run_ingestion_once` has four commits — `.index` found the first. Being
after *a* commit says nothing; the invariant is being outside every
session block, and the test now checks enclosing blocks.

### Position sizing — `services/strategy/sizing.py`

Sizing was one line: `cash * (base_position_pct/100) * size_multiplier`.
On a ~1 SOL account, measured:

| grade | notional | sunk fees as % of notional |
|---|---|---|
| COPY_SMALL | 0.005 SOL | **24%** |
| COPY_NORMAL | 0.010 SOL | 12% |
| COPY_HIGH | 0.020 SOL | 6% |

`source_value_sol` was carried in `StrategyContext` and **never read** —
the size of the trade being copied had no influence on the copy.

Replaced by a deterministic cap ladder: CASH (after fee reserve),
PER_POSITION, TOKEN_EXPOSURE, TOTAL_EXPOSURE, SOURCE_SIZE, LIQUIDITY.
Every cap is recorded whether or not it bound, and exactly one is marked
binding. A position below the viability floor is REFUSED, not sized
small.

`COPY_CAPITAL_SOL` (default 1.0) replaces the hardcoded
`PAPER_STARTING_CAPITAL_SOL = 10.0`, which had made every percentage
limit describe a book ten times the real one.

Risk ceilings retuned to match: 2/5/25% -> 10/12/60%. Sizing targets 8%,
strictly below the 10% veto ceiling, so sizing decides and risk backstops.

### Liquidity — the veto is gone, the uncertainty is not

APPROVED CHANGE. `_check_liquidity` vetoed when `liquidity_usd` was None
and below a flat $1,000. Reproduced across the range at the configured
$200/SOL reference rate:

```
source buys 0.5 SOL -> proxy $100  -> VETO
source buys 2.0 SOL -> proxy $400  -> VETO
source buys 4.9 SOL -> proxy $980  -> VETO
```

Every source buy under 5 SOL was refused as illiquid — the product's
core case. Absent depth now sizes down under
`UNKNOWN_LIQUIDITY_CAP_PCT` and is labelled `UNKNOWN_NO_DEPTH_DATA`;
the veto now scales with OUR SHARE of known depth.

**A second, subtler instance of the same defect was found and fixed.**
`liquidity_proxy_sol` sums prints WE have stored. For a token first seen
moments ago that is the source's own buy, so "liquidity" IS the source
trade size. Capping at 2% of it limited every copy to a fraction of what
the source staked: a 0.5 SOL source buy sized to 0.01 SOL and was then
refused as uneconomic. `liquidity_evidence()` now returns the print
COUNT alongside the volume, and below `MIN_LIQUIDITY_PRINTS` (3) the
figure is treated as UNKNOWN rather than as a small number.

| Mutation | Result |
|---|---|
| Source-size cap ignored | **3 failed** |
| Fee reserve not withheld | **2 failed** |
| Single print treated as depth evidence | **3 failed** |
| Min-viable check removed | **survived, then 1 failed** |
| Unknown liquidity vetoes again | **8 failed** |

The min-viable mutation survived because the cost-ratio check rejected
the same cases. The two guards overlap almost everywhere; the window
between them (0.012-0.015 SOL) is now tested directly.

### Migration `0014_decision_sizing_record`

Eight nullable columns on `decisions` plus a partial index. Strictly
additive, no backfill — NULL means "decided before sizing was recorded",
which is true.

The size previously reached the database only as
`trade_intents.amount_sol`, and an intent exists **only when the decision
was to trade**. Every SKIP therefore lost the whole capital story, and
"the wallet is not good enough" was indistinguishable from "we could not
fund it".

| Check | Result |
|---|---|
| Migration alone creates the schema | 8/8 columns + index, after dropping the columns and rewinding to `0013` so `create_all` could not mask it |
| Downgrade | clean; `decisions` intact |
| Re-upgrade | clean |
| Model/migration divergence guard | added to `EXPECTED_COLUMNS`/`EXPECTED_INDEXES` |

### Trade scope — `services/tokens/scope.py`

`classify_parsed` treated any SOL<->SPL swap as a copyable BUY, so a
rotation into USDC or an LST was indistinguishable from a meme-coin
entry.

**It is a DENY LIST and the module says so.** There is no structural
test for "is this a meme coin"; what can be established is the opposite.
`in_scope() == True` means "not known to be out of scope", never
"confirmed meme coin". Over-inclusion is the chosen failure mode because
sizing and risk still bound it.

The gate is on the BUY path only. **An exit is never blocked by scope** —
otherwise adding a mint to the list would strand inventory the system
could not sell. It runs AFTER `create_signal`, so an observed-but-not-
copied trade still appears in the feed, and it does not fabricate a
copy score or a risk approval for a decision neither stage made.

| Mutation | Result |
|---|---|
| Scope gate removed | **3 failed** |
| Scope also applied to the sell path | **1 failed** |
| Scope skip fabricates a copy score | **1 failed** |

### STILL TRUE, AND UNCHANGED BY THIS PHASE

- **No real Helius event has traversed the pipeline.** Gate H is open.
- **There is no execution.** `ExecutionProvider` and `WalletSigner`
  remain abstract with zero implementations; `live_execution_supported()`
  still returns False unconditionally. Nothing here changed that.
- Phantom is not wired: all five `@solana/*` packages are installed and
  `grep "@solana" frontend/src` returns nothing.
- `user_positions` is still never written, so
  `GET /api/portfolio/overview` still counts open positions from an
  empty table.
- Unrealised P&L is still permanently UNKNOWN for live paper positions —
  nothing sets `mark_price_sol` outside `portfolio_simulator`, which is
  replay-only.

Sizing has been verified by unit test and by direct arithmetic. It has
**not** been exercised against a real chain event, because no real chain
event has ever reached the pipeline.

---

## FRONTEND/BACKEND CONNECTIVITY (2026-08-20)

The dashboard reported "Cannot reach the backend at http://localhost:8000.
Is it running?" while the backend was running. Three independent causes,
all reproduced against the running application.

### Cause 1 — a 500 is not distinguishable from an outage

`ServerErrorMiddleware` is the outermost ASGI layer, OUTSIDE
`CORSMiddleware`, so an unhandled exception produced a 500 carrying no
`Access-Control-Allow-Origin`. Measured:

```
GET /api/health          -> 200  access-control-allow-origin: http://localhost:3000
GET /api/activity        -> 500  <no ACAO header>
```

The browser rejects such a response before JavaScript sees it, and
`fetch` rejects with a bare `TypeError` — identical to an unreachable
host. Every server-side fault was therefore displayed as a stopped
process, which is how a schema mismatch was reported as an outage.

`api/errors.py` catches inside the CORS layer and returns a JSON 500
with `backend_reached: true`. Ordering is the mechanism and is asserted
structurally: `add_middleware` prepends, so CORS is added LAST.

### Cause 2 — /api/health/detailed raised AttributeError

`is_connected` used `self._ws.open`, removed in websockets 14. The
process was launched with the SYSTEM interpreter (websockets 15.0.1)
rather than the venv (10.4, matching the `>=9.0,<12.0` pin). The one
endpoint an operator uses to diagnose a sick system was the endpoint
that broke. Now version-tolerant and fails closed — an unrecognised
socket shape reports NOT connected.

### Cause 3 — /api/activity 500s against the remote schema. MINE.

`column decisions.source_value_sol does not exist`. Migration `0014`
added sizing columns to the `Decision` model; remote Supabase is at
`0007`. Verified that `0008`-`0013` add **zero** columns to `decisions`,
so this endpoint worked against the remote schema until `0014`.
**This regression was introduced by the sizing work in this session.**
It is NOT fixed — see OPEN below.

### CORS is deliberate, not a wildcard

`CORS_ORIGINS` stays explicit. In development only, an anchored
loopback pattern additionally allows `http://localhost:<any port>`,
because Next picks 3001 when 3000 is busy and the resulting CORS
refusal is indistinguishable from an outage. Forced off outside
development by `cors_settings()`, so production cannot inherit it by
omission. Verified refused: `localhost.evil.com`, `notlocalhost:3000`,
`https://localhost:3000`, any public origin.

### NEXT_PUBLIC_API_URL was dead configuration

Next reads env files from the Next project root (`frontend/`), never
from the repository root. The root `.env` entry reached nothing; the app
ran on the fallback in `api.ts`. Removed from the root `.env` with a
pointer, and `frontend/.env.example` added. `backend/.env` is a SYMLINK
to the root `.env`, which is why the backend loads it from either
working directory — that part was already correct and was left alone.

### Evidence

| Check | Result |
|---|---|
| Four endpoints, schema-matched DB | `/api/health` 200, `/api/health/detailed` 200, `/api/activity` 200, `/api/activity/summary` 200, all with ACAO |
| Live Activity page, real browser | renders the empty-feed state; no "cannot reach" message |
| HTTP 500 in browser | "Backend error — HTTP 500", `backend reached: true` |
| CORS refusal in browser | "Backend reachable, but the browser blocked the response", `failure: BLOCKED` |
| Backend stopped, in browser | "Backend not reachable", `failure: NETWORK`, `backend reached: false` |
| In-page fetch matrix | 500 returns a READABLE status instead of rejecting the fetch |
| Local regression | **1901 passed**; 24 new connectivity tests |
| Fault injection | middleware order reversed **1 failed**; envelope removed **1 failed**; regex unanchored **5 failed**; production inherits pattern **1 failed**; `.open` restored **2 failed** |

### `test_gate_h_runner.py` — 3 environment-dependent failures

Fail iff a `uvicorn app.main` process is running concurrently: the
preflight in `scripts/gate_h_run.py` refuses on the competing process
before reaching the condition those tests assert. Proven by toggling:
backend up **3 failed / 32 passed**; backend down **35 passed**.
Pre-existing, not caused by this work. An earlier claim in this session
that they were "environmental" was asserted before it had been
demonstrated; the demonstration is above.

### OPEN — remote schema drift is now blocking a real endpoint

Remote Supabase is at `0007`; the repository head is `0014`. `/api/activity`
returns 500 against it. `event_observations` and `ingestion_jobs` are
also absent, so the inbox and ingestion workers cannot claim work.

**No migration has been applied to Supabase and none is authorized.**
Applying `0008` changes the transaction identity from a global UNIQUE on
`signature` to `(wallet_id, signature)`, and `0011` needs the duplicate
risk-event remediation runbook run first. This is an operator decision
on production data, not a mechanical step.

### Worker health UNDERSTATES failure

`/api/health/detailed` reported `inbox_worker: RUNNING ... 0 failed`
while the log carried 11 `UndefinedTableError` loop errors. Loop-level
errors increment neither `processed` nor `failed`, so a worker that
cannot claim anything at all reads as healthy. Same class as the
listener issue already fixed ("STOPPED must never read as healthy").
NOT fixed in this phase.

---

## REMOTE SCHEMA ALIGNED — 0007 -> 0014 (2026-08-20)

**The remote drift P0 is CLOSED.** Supabase was at `0007_trace_notes`
while the repository head was `0014`. It is now at `0014`.

Authorized explicitly by the operator. Executed with a full logical
backup taken first and every migration guard left intact.

### Target, confirmed before touching anything

| Fact | Value |
|---|---|
| host | `aws-0-ap-northeast-1.pooler.supabase.com` (session pooler) |
| database | `postgres`, PostgreSQL 17.6 |
| revision before | `0007_trace_notes` |
| tables before | 31; `event_observations`, `processing_attempts`, `ingestion_jobs` all ABSENT |
| permissions | `CREATE` on `public` = true, not superuser |

### Backup

`backups/supabase-pre-0008-to-0014-20260820-223558.sql` — 24 MB plain
`pg_dump`, verified to contain 2210 `wallet_transactions`, 58
`decisions`, 59 `risk_events`, 79 `signals`.

Local clients were `pg_dump` 16.15, which refuses a 17.6 server;
`postgres:17-alpine` was pulled for a version-matched dump. `backups/`
was added to `.gitignore` — the file holds real production rows.

### Preconditions — 6 of 7 passed on inspection

| Revision | Precondition | Result |
|---|---|---|
| 0008 | no duplicate `(wallet_id, signature)` | 0 — OK |
| 0009 | no signal with >1 decision | 0 — OK |
| 0010 | tables absent | OK |
| **0011** | **no decision with >1 risk event** | **1 — BLOCKED** |
| 0012 | three FKs onto `decisions` must exist | all present, `NO ACTION` |
| 0013 | table absent | OK |
| 0014 | columns absent | OK |

An intermediate check reported the 0012 foreign keys as MISSING. That
was a script defect, not a schema fact: asyncpg returns `confdeltype`
as bytes (`b'a'`), which missed a string-keyed lookup. Corrected against
raw `pg_constraint` output before proceeding.

### 0011 remediation — runbook executed, category 1

```
decision_id 67e9f7c6-69fd-469c-a4cd-acb2f668420c
  7ccc5a0f-...  RISK_APPROVED  18:07:01.711147  notional 0.05     KEPT
  aae9e952-...  RISK_APPROVED  18:07:53.242889  notional 0.04975  ARCHIVED + REMOVED
```

Both rows `RISK_APPROVED`, same `copy_score` 73.2, same action
`COPY_SMALL`, both `correlation_id` NULL — runbook category 1, same
verdict recorded twice. The decision row's `created_at` is
`18:07:01.711147`, IDENTICAL to the first event, so the first is the
verdict the system acted on and the second is a spurious retry 52
seconds later.

Archived to `risk_events_archive` before removal. One id, named
explicitly, guarded so the transaction rolls back whole unless exactly
one row is archived and exactly one removed. `risk_events` 59 -> 58;
archive holds 1. **No other production row was modified by this work.**

The first attempt was refused by the harness safety classifier. That was
correct behaviour for a production delete and was reported rather than
worked around; the operator then approved it explicitly.

### Application of 0008-0014

Applied ONE REVISION AT A TIME, not `upgrade head`, so a refusal would
stop at exactly that revision leaving a valid resting point. All seven
succeeded.

A first run failed before touching the database: `Config.set_main_option`
is a ConfigParser and read the percent-encoded password as interpolation
syntax, raising `ValueError` **and printing the credentialled URL into
the failure output**. Switched to the `DATABASE_URL` environment
variable, which `migrations/env.py` reads and which
`scripts/bootstrap_test_db.py` already used for the same reason.

### Post-migration verification — all passed

| Check | Result |
|---|---|
| revision | `0014_decision_sizing_record` |
| new tables | `event_observations`, `processing_attempts`, `ingestion_jobs` all present |
| sizing columns | 8 of 8 on `decisions` |
| row counts | every table unchanged; `risk_events` 59 -> 58 (the archived duplicate) |
| `uq_wallet_tx_wallet_signature` | present; global `UNIQUE(signature)` dropped |
| indexes | `uq_decisions_signal_id`, `uq_risk_events_decision_id`, `ix_decisions_binding_constraint`, `ix_decisions_wallet_id` |
| FK delete rules | all three now `CASCADE` |
| endpoints | `/api/health` 200, `/api/health/detailed` 200, `/api/activity` 200 (79 events), `/api/activity/summary` 200 |
| `UndefinedTableError` | **0 occurrences**; 0 errors of any kind in the post-migration log |

### Worker health no longer reports a broken worker as RUNNING

Loop-level errors increment neither `processed` nor `failed` — they
occur before an attempt exists — so a worker whose claim query raised on
every iteration reported `RUNNING ... 0 failed`. Measured before the
fix: 11 `UndefinedTableError` loop errors logged, health green.

`consecutive_loop_errors` is now tracked, reset by any completed
iteration, and `DEGRADED_LOOP_ERRORS = 2` flips the component to
DEGRADED. Two rather than one: a single transient error on a ~940ms link
is normal and self-healing.

Proven live against a database missing the tables:
`inbox_worker status=DEGRADED consec=4`, detail naming the real cause.

### NEW FINDING — `/api/activity` is correct but too slow to poll

Now that it returns data, its latency is visible: **16.5s / 5.1s /
13.1s** across three runs, 109 KB for 79 events. `/api/activity/summary`
~3.0-3.4s; `/api/health/detailed` ~1.0s.

The dashboard polls activity every 2 seconds, so requests overlap
permanently and the page sits on "Loading activity…". This is the known
~940ms Tokyo round trip multiplied by several sequential queries, not a
new defect — but it was invisible while the endpoint 500'd. NOT fixed.

---

## LIVE ACTIVITY LATENCY (2026-08-20)

`/api/activity` measured 5-19 s while the dashboard polled every 2 s, so
the page sat in "Loading activity…" permanently.

### Measured first — the cost was not where it looked

Instrumented the real `fetch_activity` against real Supabase:

| Stage | Baseline |
|---|---|
| 7 sequential round trips | 5109-12779 ms |
| python assembly | 14-48 ms |
| json serialization | 1.2-4.4 ms |
| session acquisition | 0.1 ms |
| **server-side execution of the slowest query** | **0.3 ms** |

The database was never the problem. `EXPLAIN ANALYZE` on the slowest
query returned in 0.3 ms while the call took 1.5-2.4 s.

### Three causes, each measured

**1. Pooler mode decided by HOSTNAME, not port. The dominant cost.**
`_is_transaction_pooler` returned True for any host containing
`pooler.supabase.com`, matching the SESSION pooler on :5432 that this
project uses. The transaction-mode branch then disabled the statement
cache — as its own comment warned, "This costs extra round trips."
Without a cache asyncpg re-parses and re-describes every statement.

    same connection, same database, `SELECT 1`:
      transaction-mode settings   p50  581 ms
      session-mode settings       p50  190 ms      3.06x

391 ms wasted on EVERY query. Now decided by port, which is what the
docstring always claimed and what the `else` branch already described.

**2. Seven sequential round trips.** Each stage needed only the
PREVIOUS stage's ids, never its siblings', so six trips waited for
nothing. Two `asyncio.gather` waves replace six sequential trips. Each
concurrent query takes its OWN session — an AsyncSession is one
connection and is not concurrency-safe. Every caller works over
committed data, so a sibling session sees exactly what `db` would.

**3. Over-fetching.** `select(WalletTransaction)` pulled the full row
including `raw_data`, the complete Helius payload — ~5 KB per row,
**378 KB per page** — for two fields (`value_sol`, `dex`). Every query
now uses `load_only` naming exactly the columns the feed reads.
`load_only` fails loudly on an unloaded column, so the lists are a
contract with the assembly loop rather than a guess.

Deliberately NOT done: joining the six lookups into one statement.
`trade_intents` is not 1:1 with a decision, so a join would multiply
rows. The existing last-wins collapse is preserved unchanged.

### Result — HTTP GET /api/activity, real Supabase

| | n | min | p50 | p95 | max |
|---|---|---|---|---|---|
| BEFORE | 4 | 5.14 s | 14.81 s | 19.43 s | 19.43 s |
| AFTER | 10 | 2.07 s | **2.53 s** | 3.22 s | 3.22 s |

**5.8x at p50.** `fetch_activity` in isolation, pool warm, n=12:
p50 2202 ms, p95 3053 ms (was p50 5542 ms).

### Response semantics — proven identical, not asserted

Captured the full payload before and after and compared:

```
events            79 -> 79      same event_id set: True
missing after      0            new after: 0
field-name differences across all events: NONE
value differences: 0
```

Filters verified: side=BUY 59, side=SELL 20, decision=SKIP 45,
COPY 11, WATCH 2, wallet filter 72 with 1 distinct wallet. Cursor
paging: page2 zero overlap with page1, strictly older, both ordered
newest-first, invalid cursor still 400.

### Frontend request behaviour

`if (error) return <ErrorPanel/>` discarded an already-rendered feed on
ANY error, so one failed background poll threw away valid data. Now
only when there is no data; otherwise a banner appears ABOVE the feed.
Added `keepPreviousData` (a filter change no longer blanks the page),
`dedupingInterval: 4000` (wider than measured p95, so only one activity
request is ever in flight per stream), and an `updating…` marker.

Verified in the browser across an uncached filter change, sampling the
DOM every 100 ms for 11.2 s:

```
rows 59 -> 2 (swapped at 5185 ms)
samples with empty feed:            0
samples showing "Loading activity": 0
samples showing "updating…":        5
```

With the backend stopped mid-session the feed stayed rendered and was
never replaced by an error panel.

### LIMITATION

p50 is 2.53 s, not sub-second. The floor is the link: a bare
`SELECT 1` to Supabase Tokyo costs ~190 ms with the statement cache on,
and the feed needs three dependent waves. Going lower means moving the
database closer or restructuring the query into one statement — the
latter was rejected above on row-multiplication grounds. The dashboard
is usable because data stays on screen during refresh, not because the
request is fast.

The `updating…` marker only appears while the tab is visible; SWR
pauses polling on hidden tabs. The stale-data banner is correct by
construction and type-checks, but was NOT observed rendering — the
browser pane reports `visibilityState: hidden`, so SWR would not
revalidate and no error could surface.

---

## END-TO-END PIPELINE PROOF (2026-08-21)

One real Solana swap traversed the complete durable pipeline, from the
ingestion boundary to a persisted decision, a paper fill and a visible
dashboard row.

### CORRECTION — the "no real event" claim in this file was STALE

The UNPROVEN section says "REAL_EXTERNAL_EVENT — no real Helius event
has traversed the pipeline". That was true when written and is **false
now**, and I repeated it earlier in this session without checking:

```
pipeline_traces by event_source
  UNKNOWN         107   2026-08-16 .. 2026-08-17
  FIXTURE          68   2026-08-16 .. 2026-08-16
  REAL_EXTERNAL    13   2026-08-19 .. 2026-08-19
```

Thirteen genuine chain events reached the pipeline on 2026-08-19, all
from `Hw6krLfpSCp8…`: 9 stopped at `persisted` (they were TRANSFERs),
**2 reached a persisted decision** with signal + risk event, 1
`received`, 1 `skipped`. Zero reached a trade intent or paper order.

Those ran through the LEGACY `handle_wallet_event` path. `event_
observations` held 0 rows, because the inbox tables did not exist on
Supabase until migration 0010 was applied on 2026-08-20 — so the path
the runtime is actually wired to had processed nothing at all.

### DEFECT FOUND — the durable path could never classify a swap

`inbox/runner.py` called `provider.get_transaction(signature)` and
passed the result straight to `classify_parsed`.
`get_transaction` has no wallet context, and
`_parse_helius_transaction` computes net asset flows only
`if wallet_address and success`. Parsed without a wallet, EVERY
transaction returns `is_swap=False` with `token_in_address`,
`token_out_address` and `value_sol` all None.

`pipeline/live.py` re-parses with the wallet address and carries a
comment explaining exactly why. The inbox runner did not. The two paths
disagreed about what a swap is, and the one in production was the one
that could never find one.

Consequence: `classify_parsed` returns AMBIGUOUS, the runner returns
before the decision chain, and no Signal, Decision, position size, risk
verdict or paper order is ever produced. **The durable pipeline could
observe a copy-trade and never decide about it.**

Reproduced on a real PUMP_AMM swap
(`3xxfDWmLYkJz2d6ncNVpVvUp1gxJFQqD3NYdW…`): Helius reported
`is_swap=True`; the pipeline stored `is_swap=False`, `value_sol=NULL`,
both token sides NULL.

FIX: re-parse with `claim.wallet_address` before classifying, exactly
as the live path does. Four lines. Regression test
`tests/unit/test_inbox_parses_with_wallet.py` (8 tests); removing the
re-parse fails it.

### THE PROVEN TRACE

Real PUMP_AMM swap, never previously stored, on a genuinely MONITORING
`wallet_type=REAL` wallet the listener holds a live subscription for.

```
signature   S5K18wVuHeTYVBAAQiBhyj6UA6xQ5cYezye5mnpsJAkXhX5ABPb5ysaHvtFztV4qRUByae7aYDigFhgkrPeGw2B
wallet      Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn
block_time  2026-08-20 11:49:21+00:00   dex=PUMP_AMM
```

| Stage | Evidence |
|---|---|
| wallet stored + active | `wallet_id 974a9578…` MONITORING, REAL, 782 txs |
| ingestion boundary | `receive_observation` -> accepted, `observation_id f16042d7…` |
| durable persistence | `event_observations` state=RECEIVED, source=UNKNOWN |
| worker claim | RECEIVED -> PROCESSING (gen 1, worker `…33250:15`) -> COMPLETED |
| attempt history | `processing_attempts` attempt 1 outcome=SUCCEEDED |
| parse | `wallet_transactions 1b671693…` **is_swap=True**, value_sol=1.70000228 |
| classification | BUY (SOL in, token out) |
| scope | token `2hcXKoWA…pump` in scope; not on the deny list |
| strategy | `signal 0adc8db9…` copy_score 68.9, action COPY_SMALL |
| sizing | source 1.70 SOL -> approved **0.02284139 SOL**, bound by CONVICTION_REQUEST, liquidity UNKNOWN_NO_DEPTH_DATA |
| risk | `risk_event d68b3625…` RISK_APPROVED |
| decision | `decision 32348a09…` outcome=COPY, risk_verdict=APPROVE |
| intent + execution | 1 trade intent, 1 paper order `aae5e1c4…`, position `644df4db…` |
| trace | `correlation_id c646a957…` outcome_stage=**paper_filled** |
| API | `/api/activity` shows SOURCE_BUY / COPY_ENTRY / PAPER_FILLED |
| UI | top row: `BUY 2hcXKoWATd… 69 COPY APPROVE 0.0228 SOL PAPER_FILLED` |

Source staked 1.70 SOL; the system copied 0.0228 SOL — the sizing engine
doing exactly what it was built for on a ~1 SOL book.

### Duplicate protection — verified by re-injection

Re-injecting the identical signature returned `duplicate=True`,
`observation_id=None`, and created **zero** new rows:

```
before {"event_observations":1,"wallet_transactions":1,"signals":1,
        "paper_orders":1,"decisions":1,"risk_events":1}
after  identical
```

### PROVENANCE — stated precisely

The observation is labelled **UNKNOWN**, not REAL_EXTERNAL. The data is
genuinely from the chain, but delivery was injected at the boundary
rather than arriving over the WebSocket, and the provenance capability
is module-private to the listener. It could not be forged, and was not.

**Gate H — a REAL_EXTERNAL event through the DURABLE path — remains
open.** It requires a monitored wallet to trade while the listener is
connected.

### Trading mode during the trace

`TRADING_ENABLED=true` was set **as a process environment variable on
the trace backend only**; `.env` still reads false. Mode was PAPER from
the database. PAPER holds no key, signs nothing and submits nothing;
`live_execution_supported()` still returns False, so LIVE stays
structurally unreachable. Without the gate open the trace stops at
`no_execution` and never reaches strategy, sizing or risk.

Local regression: **1925 passed** (3 `test_gate_h_runner` failures occur
only while a `uvicorn app.main` process is running).

---

## CONNECTION BUDGET — VERIFIED (2026-08-21)

### Supavisor client capacity vs pg_stat_activity — they are DIFFERENT

The stability report asserted that retained upstream sessions were
reusable rather than consumed client slots. That was an assumption.
Measured, with the backend stopped:

```
baseline visible upstream sessions        1
client connections admitted one at a time 15
attempt 16                                REFUSED (EMAXCONNSESSION)
after releasing all 15, re-admission      OK — while pg_stat_activity
                                          still showed 15 upstream
```

**Capacity is exactly 15, and it is a CLIENT limit.** Re-admission
succeeded immediately with 15 upstream backends still visible, which
proves retained backends are reusable pool resources, not consumed
slots. `pg_stat_activity` counts PostgreSQL backends; Supavisor's cap
counts clients. Reading one as the other is a category error.

This also explains the original ~10-minute lockout: those clients were
`pkill`ed, so Supavisor kept the client sessions bound until it noticed
the sockets were gone. Cleanly disposed connections return capacity
**immediately** — demonstrated above.

Cycle 1 baseline 4 vs cycle 2 baseline 9 were simply different counts of
retained upstream backends from prior work. Neither consumed capacity.

### The budget is for ONE process, and that is now stated

The earlier invariant `ceiling * 2 <= capacity + 1` is WITHDRAWN. It
encoded "two 8-connection processes reaching 16 against a capacity of
15 is acceptable", which is not an invariant.

**Multiple simultaneous backend processes are NOT supported**, and not
because of connections:

- `docker-compose.yml` and the Dockerfile run `uvicorn app.main:app`
  with no `--workers`
- `RuntimeServiceManager` is a module-level singleton owning the
  WebSocket listener; a second instance duplicates every subscription
- `scripts/gate_h_run.py` refuses to start when a competing
  `uvicorn app.main` exists

The invariant is now: **a single supported deployment cannot exhaust
capacity.** 8 of 15, 7 reserved. A test also fails if `--workers`
appears in compose, because that would silently break the premise.

### The 8.1 s overlapping-load request — diagnosed, no defect

Instrumented per-request (an earlier attempt used a shared global list
and cross-contaminated the concurrent measurements, producing a
negative assembly time — corrected with contextvars):

```
slowest concurrent request        6971 ms
  pool checkout wait                 0.0 ms
  SQL round trips (7)             6779.6 ms   97.3%
  python assembly                   13.9 ms
  json serialization                 0.9 ms
  unaccounted                      176.1 ms

fastest concurrent                1669 ms   (SQL 1480 ms)
isolated                          1593 ms
```

**Pool checkout was 0.0 ms in every request.** The pool never blocked,
so this is NOT starvation, NOT `pool_size=8`, NOT removing overflow.

The queries themselves slow down under concurrency — same statement,
isolated vs contended:

| statement | isolated | contended |
|---|---|---|
| signals | 348 ms | **3136 ms** |
| decisions | 183 ms | 1498 ms |
| trade_intents | 171 ms | 716 ms |
| the rest | ~175 ms | ~355 ms |

Seven concurrent clients queue through one pooler over a ~175 ms link
to Tokyo. Per-statement latency inflates roughly with concurrency. It
degrades gracefully — every request returned 200, bounded, no
exhaustion — so this is a property of a remote database, not a defect.

It independently confirms why sequential beat concurrent earlier:
adding concurrency to a contended link makes each query slower.

The ~172-176 ms "unaccounted" is constant across every request
including the isolated one: one extra round trip for session
setup/teardown.

Local regression: **1944 passed, 0 failed.**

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
| **H** Real Helius event | **UNPROVEN** | `events_received: 0`. All evidence FIXTURE or INJECTED. The provenance boundary is now structural (see PROVENANCE), but no real event has arrived |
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
| Full regression (Supabase, historical) | `pytest tests/ -v` | **652 collected, 652 passed, 0 failed, 0 errors, exit 0, 26m33s** (2026-08-17 21:07:45–21:34:19 PKT) — **predates** the REAL_EXTERNAL and SELL-execution corrections |
| **Full regression (local, current tree)** | `./scripts/test-local.sh` | **1349 collected, 1349 passed, 0 skipped, 0 failed, 0 errors, exit 0, 109.98s** (2026-08-19 19:32:38–19:34:31 PKT) — repeated from a second reset database: 1349 passed, 109.53s, exit 0, zero residue verified by query both times |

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

**Hardening after review (2026-08-17).** Two observability gaps were
found by inspection of the committed tree and corrected. Neither changes
strategy, risk, scoring, accounting, price causality, correlation
semantics, dataset identity or eligibility.

1. *Real external provenance.* `BlockchainListener` built its event dict
   without `event_source`, so `live.py`'s
   `event.get("event_source", "UNKNOWN")` would have traced a genuine
   Helius event as UNKNOWN — an outcome that could never satisfy Gate H.
   The listener now stamps `REAL_EXTERNAL` explicitly at the ingestion
   boundary. The label is never inferred from wallet type, address shape
   or signature format, because an inference a fixture could satisfy
   would let a fixture pose as live-path proof. FIXTURE and INJECTED keep
   their meanings; UNKNOWN remains the absence of a label.
2. *SELL execution latency.* The BUY path timed `submit_entry`; the SELL
   path called `submit_exit` with no boundary, so exits reported no
   execution duration and the latency picture covered half the lifecycle.
   The exit loop is now measured. Where no position exists or no exit
   price can be derived, execution is SKIPPED with an explicit reason and
   a null duration rather than a fabricated zero.

Targeted verification of both: `tests/unit/test_event_provenance.py`
8 passed (0.17s); `tests/unit/test_g2b_observability.py` 51 passed
(0.70s); `tests/integration/test_trace_entrypoint_e2e.py` **18 passed,
0 failed, exit 0** (16m16s). The full regression above predates these two
corrections.

**Environmental limitation — resolved for the regression suite.** Two
attempts to re-run the full regression against Supabase on the current
tree failed environmentally, never reproducibly:

- run A: `ConnectionDoesNotExistError` (socket `recv` timeout) on a
  single-row indexed SELECT — 661/662, exit 1
- run B: `QueryCanceledError: canceling statement due to statement
  timeout` on `DELETE FROM users WHERE id = $1` in namespace teardown,
  already under `SET LOCAL statement_timeout = '180s'`; the run had
  managed 31 of 662 tests in 36m37s before being stopped

Both failed in code untouched by this phase, and both passed in isolation
(20.60s and 78.68s). The cause was the ~940ms shared remote link, not the
product. The regression suite now runs against local PostgreSQL — see
TEST INFRASTRUCTURE below. Test isolation remains correct by
construction: each test owns a user, and one raw delete cascades exactly
its rows.

---

## TEST INFRASTRUCTURE (2026-08-18)

**The ordinary regression no longer depends on Supabase.**

| | |
|---|---|
| Test database | **LOCAL POSTGRESQL TEST INSTANCE** — PostgreSQL 16.15, `127.0.0.1:5433/wallet_autopilot_test` |
| Command | `./scripts/test-local.sh` |
| Current-tree local full regression | **PASS** — 1349/1349, 0 failed, 0 errors, 0 skipped, exit 0, **109.98s**; repeated **109.53s**; zero residue verified by query both times; clean under `-W error::DeprecationWarning` |
| Latest commit | `0d72103` + this phase — see GIT |
| Previously, on Supabase | 27–50 minutes, with non-reproducible transport failures |
| Measured RTT | local **p50 0.493ms** vs Supabase **~940ms** |
| Readiness | `pg_isready` polled, never a fixed sleep |
| Determinism | database dropped and recreated per run; container stays warm |
| Schema | `Base.metadata.create_all` then **`alembic upgrade head`** — the chain genuinely executes; `alembic current` == `alembic heads` == `0007_trace_notes` |
| Remote acceptance | `scripts/test-supabase.sh` — **8/8 read-only against Supabase**, RTT p50 188.8ms, host-bound project identity verified **in Python**, remote at `0007_trace_notes`; read-only proven from the parsed SQL, not the docstring |
| Runner concurrency | whole-lifecycle lock — `scripts/testlock.py`, one `O_CREAT\|O_EXCL` write carrying the owner PID |

Three database roles are now distinct: local development (`:5432`), local
test (`:5433`, disposable, tmpfs), and Supabase (acceptance / migration /
live only).

**The remote boundary is structural, not advisory.** It is enforced during
pytest collection, so it holds for any invocation — a shell-script check
would only have protected people who use the shell script, and
`WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/` sailed straight past it,
pointing the destructive integration suite at Supabase. Verified
behaviourally, including through subprocess `pytest` runs:

| Invocation | Result |
|---|---|
| `pytest tests/` | local only |
| `ACCEPTANCE=1 pytest tests/acceptance` | remote allowed (SELECT-only) |
| `ACCEPTANCE=1 pytest tests/integration` | **refused**, exit 4 |
| `ACCEPTANCE=1 pytest tests/` | **refused**, exit 4 |
| `ACCEPTANCE=1 + ALLOW_REMOTE_MUTATION=1` | allowed, deliberate |

**Remote access is granted per FILE, not per directory or path.** The
allowlist lives in `tests/database.py`. `ALLOW_REMOTE_MUTATION=1`
authorises an approved *category* — currently empty, since nothing has
been approved to write to the real database — rather than whatever paths
appear on the command line. Dropping a new file into `tests/acceptance/`
grants it nothing.

**Project identity is host-bound.** Both conditions must hold: the
hostname is a Supabase-served host in a form this application uses
(`db.<ref>.supabase.co` or `*.pooler.supabase.com`), **and** the project
reference matches `SUPABASE_URL`. The username alone is not proof —
anyone can run a server whose users are named `postgres.<our_ref>`, and
without the host check that server would pass a reference comparison and
receive whatever the acceptance suite runs. Refused: correct reference on
a foreign host, `supabase.co.attacker.net`, a different project on a real
Supabase host, and any malformed URL. The check reads no secret and
prints none.

**The Python layer is authoritative, not the shell scripts.** Identity is
validated inside `resolve_test_database_url`, so a direct
`WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/acceptance/...` — which never
runs `test-supabase.sh` — is checked too. Proven by real pytest
subprocess runs: a foreign remote host, a different Supabase project, the
right reference on a foreign host, an arbitrary remote database, a local
database and a malformed URL are each refused with `WrongRemoteTarget`
**before any connection is opened**. The script keeps its own check as a
second line of defence.

**Destruction and connection are separate decisions.** They used to share
one validator, and `assert_safe_for_tests` returns early in acceptance
mode — legitimately, since a read-only subset runs against Supabase. The
bootstrap reused it, so `WALLET_AUTOPILOT_ACCEPTANCE=1` made a
*destructive* primitive permissive: `_reset()` against
`prod.example.com` reached `create_async_engine`, one statement short of
`DROP DATABASE` on a remote host. Reproduced before it was fixed.

The two questions are now separate functions:

| Question | Validator | Mode-dependent |
|---|---|---|
| Which database may the suite CONNECT to? | `assert_safe_for_tests` | yes, by design |
| Which database may be DROPPED? | `assert_local_test_endpoint` | **never** |

`assert_local_test_endpoint` performs **environment-independent
destructive endpoint validation whose decision is determined by the
supplied URL and fixed repository policy**. It reads no environment
variable at all — no `acceptance_mode()`, no `os.getenv`, no
`os.environ` — so no caller, flag or ambient state can widen it. A regression asserts that property
directly, alongside behavioural proof that the same seven unsafe targets
are refused identically with the flag unset, set to `0`, set to `1`, and
with both switches on, and that `_reset()` never opens a connection for
any of them.

**The local boundary is the COMPLETE endpoint** — host, port and database
together — and both connection and destruction now require the same
single literal address:

| Endpoint | May connect | May be DROPPED |
|---|---|---|
| `127.0.0.1:5433/wallet_autopilot_test` | **yes — the only one** | **yes — the only one** |
| `localhost:5433/wallet_autopilot_test` | no | no |
| `[::1]:5433/wallet_autopilot_test` | no | no |
| `test-db:5432/wallet_autopilot_test` | no | no |
| `127.0.0.2` / `127.0.0.5` / private LAN / public IP | no | no |

Two entries were removed after checking what actually exists rather than
what the comments claimed. `test-db` is the Compose service name; it does
**not resolve on the host**, `_reset` always runs on the host, and nothing
in the repository used it — a hostname identity trusted by a host-side
destructive primitive, for a path that does not exist. `::1:5433` is
**unreachable**: the container publishes `127.0.0.1:5433` over IPv4, so
IPv6 loopback is refused at the socket; it granted trust to an endpoint
that cannot be used. Running pytest inside the network would need its own
explicit container boundary, not a shared allowlist.

`localhost` is refused for BOTH connection and destruction. It was
briefly allowed to connect on the reasoning that a connection is milder
than a DROP; that reasoning was wrong, because the ordinary suite
INSERTs, UPDATEs and DELETEs throughout its integration tests, and a
resolver-redirected name could have received real writes with no opt-in
(P1-A). A DNS name is an indirection someone else can redefine —
`/etc/hosts`, or the network for a service name — so neither path
accepts one. A regression asserts every approved host parses as an IP
address.

A loopback address alone was not sufficient proof: the **development**
database sits on the same interface at `127.0.0.1:5432/wallet_autopilot`,
so trusting "any local host" left a developer's own data one environment
variable away from `DROP DATABASE`. Now refused: the development database,
any other port, any other database name, `db:5432` (the development
compose service), other loopback addresses such as `127.0.0.5`, and a URL
with no explicit port — defaulting would land on 5432. `_reset()` itself
enforces this, verified by replacing the engine factory with a landmine
and asserting no connection is opened for six unsafe endpoints.

**What the pooler check proves, precisely.** A `*.pooler.supabase.com`
hostname does not encode a project — every project in a region shares it.
Identity rests on two facts together: the host is one Supabase itself
serves, so the endpoint is under Supabase's control rather than an
arbitrary operator's; and the DSN authenticates as `postgres.<ref>`,
which is how the pooler routes to a project. That is **routing identity,
not authentication** — it does not prove the credential is valid or that
the project belongs to this account. The direct form
`db.<ref>.supabase.co` is stronger and is also accepted. No stronger
binding exists in the current configuration, and none was invented.

`tests/database.py` **refuses** to run the suite against anything remote
rather than silently redirecting it — the namespace teardown issues real
DELETEs, so a misconfigured run could destroy real research observations.
Every run prints the database it is using in the pytest header.

**Migration strategy.** `create_all` first, then the real migration
chain. Migration `0001` records that earlier tables came from
`create_all`, so Alembic is not the authority for the base schema and
`0002` (no existence guard) fails on an empty database — but the chain
runs correctly *on top of* `create_all`, and all seven revisions execute.
An earlier version stamped head instead, which silently skipped migration
`0004` and left the test database without `ix_decisions_wallet_id` — the
index that stops a wallet delete full-scanning `decisions`. The bootstrap
now asserts that index exists, so a stamp can never masquerade as a
migration again.

**Isolation.** Every integration test now owns a namespace. The three
files that predated the abstraction (`test_activity_e2e`,
`test_live_to_paper`, `test_wallet_removal`) were converted: no shared
user, no shared wallet address, no shared signatures. Two consecutive
full runs leave **zero rows** in every table checked, where the previous
arrangement left 4 users, 2 wallets and 24 transactions.

`audit_logs` is the one FK onto `users` that does not cascade — by
design, since the model describes an immutable trail with a nullable
`user_id`. Deleting a user with audit rows raises `ForeignKeyViolation`,
verified directly. The production constraint was **not** changed; the
namespace removes its own audit rows before deleting its user, and a
regression asserts both the cleanup and the constraint's delete rule, so
a future schema change surfaces deliberately.

**Three further infrastructure defects, found by review and fixed
(2026-08-19).** Each was reproduced before being changed.

1. *Archive verification failed OPEN.* `make-archive.sh` used
   `unzip -Z1 "$OUT" | grep -qE "$FORBIDDEN"` under `set -o pipefail`.
   `grep -q` exits at the first match, `unzip` takes SIGPIPE and returns
   141, pipefail makes the pipeline non-zero, and the refusal branch is
   skipped — so the check silently passed *precisely when a forbidden
   file was present and sorted early*, and `.env` sorts early.
   Reproduced: `unzip=141, grep=0`, verdict "CLEAN", exit 0, on an
   archive containing `.env`. The listing is now written to a file and
   fully consumed, `unzip`'s status is checked separately, every
   offender is reported, and the coverage extends to `.env.local`,
   `.env.production`, `.env.staging` and more. 22 adversarial tests build
   controlled archives — including the exact failing shape, forbidden
   entry first with a listing larger than the pipe buffer — and assert no
   file *contents* are ever printed.

2. *Concurrent runners raced.* Namespaces isolate tests, not runners:
   every run targets the same endpoint and drops it. Reproduced: one
   runner's reset terminated another's live connection mid-suite,
   surfacing as a `DBAPIError` indistinguishable from a product bug. A
   whole-lifecycle lock now spans Docker check, readiness, reset,
   migrations and pytest. Released on normal exit, failure, SIGINT and
   SIGTERM; a lock whose owner is dead is reclaimed, so a `kill -9`
   cannot leave a permanently unusable one. A second runner exits 75
   (EX_TEMPFAIL) rather than corrupting the first.

3. *`redact()` leaked query-string secrets.* It handled
   `scheme://user:password@host/db` and returned anything without an `@`
   unchanged, so `postgresql://host/db?password=SECRET` was printed
   verbatim on error paths — and a URL whose userinfo *was* masked still
   leaked via its query string. Rebuilt from parsed components; secret
   query keys are masked case-insensitively, unparseable URLs reveal only
   the scheme, and the endpoint remains identifiable for diagnostics.

**Bounded adversarial review (2026-08-19).** Each finding was reproduced
before being changed; two were found only while writing the tests.

| ID | Finding | Severity | Status |
|---|---|---|---|
| P1-A | `localhost:5433` was a trusted CONNECT target for a suite that INSERTs/UPDATEs/DELETEs; a resolver could point it elsewhere | P1 | **fixed** — connection set narrowed to the single literal endpoint |
| P1-B | `mkdir` + separate PID write left an ownerless-lock window a crash could produce; only clearable by timeout | P1 | **fixed** — `scripts/testlock.py`, lock and owner in one `O_CREAT\|O_EXCL` write |
| P1-C | lock path came from an environment variable that also fed the deletion | P1 | **fixed** — fixed path derived from the repo; the test-only override is structurally validated |
| P1-D | SIGINT/SIGTERM/SIGKILL had been executed ad hoc but never permanently tested — the previous report overstated this | P1 | **fixed** — real subprocess signal tests, marked `slow` |
| P1-E | archive env policy enumerated six suffixes and missed `.env.production.local`, `.env.test.local`, `.envrc` | P1 | **fixed** — exclude every `.env*` except `.env.example` |
| P1-F | archive guard was filename-only; a secret in `config.json` would ship | P1 | **fixed** — `scripts/scan_archive_secrets.py`, reports path + rule, never contents |
| P1-G | reported executable-bit drift | **not reproduced** | HEAD and disk both `100755`; `git diff --summary` empty. A ZIP round-trip artefact, not repository state. `git archive` verified to preserve `0755` through extraction |
| P1-H | `_create_schema` ran `create_all` (DDL) with no validation | P1 | **fixed** — validates its own target; a test asserts the mutating set is exactly `_reset` and `_create_schema` |
| P1-I | remote read-only claimed only by docstring | P1 | **verified** — statements parsed from the AST; all begin `SELECT`, no mutating verb starts any fragment, no ORM writes, no namespace import |
| P1-J | `redact()` masked a blocklist of secret-sounding keys; `password2` leaked | P1 | **fixed** — inverted to an allowlist of known-safe query keys |
| P1-K/L/M | identity, destructive endpoint and identifier validation | P1 | **re-attacked**, no new defect; ~120 adversarial cases added |

Two defects surfaced only while writing the requested tests: `password2`
leaking through redaction, and the archive tests silently broken by a
variable rename (they had passed before it and were not re-run).

**Archive security closure (2026-08-19).** Six further P1 gaps, each
reproduced before being changed. All were in the archive path — the one
mechanism that decides what leaves the machine.

| ID | Finding | Fix |
|---|---|---|
| P1-A | `"${ARCHIVE_PYTHON:-python3}"` made the scanner caller-selectable: `ARCHIVE_PYTHON=true` accepted an archive containing a PEM key, exit 0. Reproduced in a scratch repo | Interpreter resolved from a fixed path; no environment variable can substitute it |
| P1-B | The archive was `git archive HEAD` but the scanner came from the working tree, so an uncommitted edit could weaken verification of committed content | The scanner is extracted from `git show HEAD:scripts/scan_archive_secrets.py`; a missing or empty HEAD copy refuses the archive |
| P1-C | `(^\|/)\.env($\|\.)` matched `.env` but not `.env/secret.txt` or `frontend/.env/secret.txt` — the same credential with a slash after it | Structural rule: any path component beginning with `.env`, files and directories alike, with `.env.example` the one exception |
| P1-D | The assignment rule enumerated six names and missed `CLIENT_SECRET`, `JWT_SECRET`, `DATABASE_PASSWORD`, `REFRESH_TOKEN` | Suffix rule over credential words plus a project-specific rule; placeholder detection retained |
| P1-E | Text members over 2 MB were skipped — fail-open for a security scanner | Streamed in 1 MB chunks with 8 KB overlap so a match cannot fall between chunks; unreadable members are reported, not skipped |
| P1-F | `.gitignore` covered four `.env` variants; `.env.production.local`, `.env.development*`, `.env.test*`, `.env.staging.local` and `.envrc` were all committable | `.env*` ignored with `!.env.example`; `.p12`, `.pfx`, `id_rsa`, `id_ed25519` added |
| P2 | `mktemp -t` is BSD-only and fails on GNU | Portable `mktemp "${TMPDIR:-/tmp}/…XXXXXX"` |
| P1-G2 | The scanner SOURCE was HEAD-pinned but its EXECUTOR was not: `command -v python3` meant a fake `python3` first in PATH made the script report an archive containing a PEM key as verified, exit 0. Reproduced | **fixed** — absolute interpreter inside the repository, no fallback; a missing venv refuses the archive rather than producing an unverified one |

The first version of the P1-D rule was **too broad** and flagged 23
legitimate application files, so no archive could be built at all —
`(?i)` let `[A-Z0-9_]*TOKEN[A-Z0-9_]*` match `token_address`. A second
attempt then lowercased values before an identifier check and dismissed
genuine credentials. Both are fixed and both directions are now
regression-tested: the scanner must not flag this repository's own source
(scanned exactly as it ships) and must still catch a real credential.

Documentation corrected in the same pass: MASTER_STATE and
`tests/database.py` both still said `localhost` was valid to connect
through, which stopped being true when P1-A of the previous phase
narrowed the connection set.

**Scanner hardening correction (2026-08-19).** The content scanner's
placeholder heuristic could hide real credentials. It dismissed any value
CONTAINING `fake`, `dummy`, `example`, `redacted`, `placeholder` or
`xxxx` anywhere inside it, and treated any all-lowercase value as a
source identifier. Reproduced against the committed scanner: **8 of 10
malicious fixtures were accepted**, including
`prefix_fake_XYZZY123456789012345`, a 30-character random lowercase
credential and a 32-character hex credential. (One case in the report,
a value containing `secret`, did *not* reproduce — `secret` was never in
the marker list.)

A placeholder must now be established by explicit FORM: an exact known
value, a template slot (`{…}`, `${…}`, `<…>`, `%s`), a recognised
template prefix anchored at the start (`your-`, `changeme`, `replace-`,
`xxx…`), or a dotted attribute path, which is code rather than data.
Vocabulary matching is gone, and the identifier rule now requires a dot —
accepting any long lowercase token as an "identifier" is precisely what
let random and hex credentials through.

Both directions are permanently regression-tested: 12 credential shapes
must be detected, 12 genuine placeholders must not, and the scanner must
never print a matched value. The tests were written first and **failed
against the committed scanner** before the fix. Self-scan of all 244
tracked members: zero false positives.

---

## PROVENANCE — WHO MAY SAY `REAL_EXTERNAL` (2026-08-19)

`REAL_EXTERNAL` is the entirety of Gate H's evidence, so the authority to
apply it is now structurally separate from the string.

**It used to be the string.** The pipeline read
`event.get("event_source", "UNKNOWN")`, so anything able to build a dict
could declare itself a genuine chain event. The documentation claimed
only the ingestion boundary could apply the label while the
implementation enforced nothing.

The authority is now the **identity of a module-private capability
object** held by `BlockchainListener`. It is attached to the event at the
one place an event genuinely arrives from the chain;
`resolve_event_source` grants `REAL_EXTERNAL` only when the object it
finds *is* that one. A declared string is never sufficient, and a claimed
`REAL_EXTERNAL` without the capability is downgraded to `UNKNOWN` rather
than honoured. `FIXTURE` and `INJECTED` remain self-declared — neither is
evidence of anything. The four persisted labels are unchanged.

**Acceptance now precedes counting.** `events_received` incremented
before the subscription was mapped to a wallet, so an unmapped
subscription could raise Gate H's headline number and produce a
`REAL_EXTERNAL` event with `wallet_address=None` — an event nobody could
say whose it was, presented as proof the live path works. A notification
is now accepted only after: it is a `logsNotification`, has a signature,
has a subscription id, that id maps to an **active** subscription
(`-1` means sent-but-unconfirmed and does not qualify), and a wallet
address is therefore known. Only then are the counters touched and the
trusted event built. Unattributed and duplicate notifications are counted
separately and exposed in `health()`.

28 adversarial tests cover this: no dict shape forges the capability, a
copied event stripped of it loses the label, a JSON round trip loses it,
unknown/missing/unconfirmed subscriptions are rejected without moving the
counter, duplicates are counted once, and provenance does not depend on
what a signature looks like.

---

## DISTRIBUTABLE ARCHIVE vs WORKING-DIRECTORY ZIP

Two different things have been confused before, so they are named
explicitly here.

**The distributable archive** is whatever `./scripts/make-archive.sh`
produces. It is built from `git archive HEAD`, so untracked and ignored
files cannot appear in it by construction.

Evidence lineage — each row is what was actually executed against that
tree, not carried forward:

| Commit | What it established |
|---|---|
| `e273eb4` | **historical** — interpreter pinning: hostile-PATH and missing-venv proofs, and the 244-member artifact inspection as of that tree |
| `0138388` | placeholder detection by form rather than vocabulary; 24 placeholder tests; self-scan of 244 members with zero false positives |
| **current HEAD** | **current archive verification** — every check below re-executed against the committed tree after the TEXT_SUFFIXES correction |

Current artifact verification, 244 members:

| Check | Result |
|---|---|
| `.env`, `backend/.env` | **0** |
| every `.env*` member | **0 except `.env.example`** |
| `node_modules`, `venv`, `.venv` | **0** |
| `__MACOSX`, `.git` | **0** |
| `.pem`, `.key`, `id_rsa`/`id_ed25519`/`.p12`/`.pfx` | **0** |
| exec bits on the three scripts | **0755** |
| content scanner executed | **yes** — proven by planting a PEM key in a clone's HEAD and observing `config.json [pem-private-key]` |
| hostile PATH replaces the scanner | **no** — a fake `python3` first in PATH is never consulted |
| missing `backend/venv` | **fails closed** — refuses, produces no archive |
| every member scanned | **yes** — no file-type filter; see the note below |

**Streaming boundary (corrected).** The streaming path had a smaller
detection domain than the whole-string path. Credential values are
unbounded in length, so a value longer than the fixed 8KB overlap and
positioned to straddle a window appeared in no single window — the first
lacked the closing quote and the carried tail began after the assignment
had started. Demonstrated with a 20KB value 10KB before the 1MB boundary:
found whole-string, missed streaming. Widening the overlap only moves the
threshold, so windows are now aligned to **lines** — no value charset
admits a newline, so a literal cannot straddle a window whatever its
length. A single line above 4MB is reported as `unscannable-oversized-line`
rather than truncated. Equivalence between the two paths is asserted for
values of 32B, 20KB, 64KB and 500KB.

**Assignment grammar (corrected).** `\s*[:=]\s*` allowed arbitrarily
many newlines between a credential name and its value, so the two
scanners were not equivalent: with 20000 blank lines between
`CLIENT_SECRET =` and its value the whole-string scanner matched and the
streaming one did not. Reproduced for both the credential-assignment and
project-credential rules. The separator is now bounded to horizontal
whitespace plus **at most one** newline — enough for a YAML key with an
indented value, and inside `OVERLAP_LINES`, so equivalence holds by
construction. Verified at gaps of 0, 1, 2, 5 and 20000 for both rules.
The same change closes a pre-existing gap: `"client_secret": "…"`, the
ordinary JSON form, matched neither the old grammar nor the first
bounded version.

**Scan coverage (corrected).** The scanner appeared to filter by
extension, but the tuple ended in `""` and `endswith("")` is always true,
so it already scanned everything while the comment claimed binaries were
skipped. Investigated rather than assumed: the archive is source only
(no binary members; the exact set is enumerated by the artifact check
rather than fixed in prose); a credential planted in `Dockerfile`,
`.gitignore`, `script.py.mako` or a `.lock` file is detected today and
would **not** be under an extension allowlist; and binary content
produces zero false positives (256KB random bytes, a PNG-like blob, a
zero-filled file, 200KB of high-entropy base64). The behaviour was right
and the comment was wrong, so the filter was removed and the policy made
explicit. An extension allowlist is the same enumeration failure that
already bit the `.env` suffix list and the credential-name list.

**A working-directory ZIP is not that**, and must never be shared. Zipping
the working tree captures `.env`, `backend/.env`, `venv/`,
`node_modules/`, `__MACOSX/` and `.git/` — everything the archive path
exists to exclude. It is a developer working copy only. Every ZIP
inspected during these phases was of that kind, which is why `.env` kept
appearing in them; that was never evidence about the archive.

---

## ACCEPTED RISKS (P2 — documented, not blocking Gate H)

Recorded deliberately so the loop stops here. None is a credible path to
data loss, credential exposure, remote-boundary bypass or fabricated
evidence under the current threat assumptions.

| Item | Why it is P2 |
|---|---|
| The runner lock is host-local | It serialises runners on one machine, not across machines sharing a database. Correct for the current single-developer setup; CI against a shared endpoint would need more |
| A local administrator can defeat the endpoint allowlist | Anyone able to edit `tests/database.py`, run `iptables`, or bind 5433 locally already has the machine. The boundary exists to stop mistakes, not a hostile root |
| Content secret scan is heuristic | It catches PEM blocks, JWT shapes, assigned credentials and real-looking DSNs. A novel encoding could evade it. It is a second layer behind gitignore and path rules, not the primary control |
| Pooler identity is routing identity | Proves a connection reaches the named project on a Supabase-controlled host; not credential validity or account ownership. No stronger binding exists in the current configuration |
| `ALLOW_REMOTE_MUTATION` still exists | Two deliberate switches plus a per-file allowlist that is currently empty. Adding a file to it is the single reviewable act that opens a write path |
| No containerized pytest mode | `test-db` was removed because it never resolved on the host. Running pytest inside the network would need its own explicit container boundary |
| Working-directory ZIPs contain `.env` | Only `scripts/make-archive.sh` produces a distributable archive; a hand-made ZIP of the working tree is not safe to share |

---

## OPEN DECISION — AUDIT-LOG RETENTION ON USER DELETION

**Unresolved. Requires a product decision; not chosen unilaterally.**

`audit_logs.user_id → users.id` is `ON DELETE NO ACTION`, the only one of
13 foreign keys onto `users` that does not cascade. The model calls it an
"immutable audit trail" and makes `user_id` nullable. Consequence,
verified empirically rather than inferred: **deleting a user who has any
audit row raises `ForeignKeyViolationError`.** Today no production path
deletes a user, so this is latent rather than broken.

The nullable column suggests `ON DELETE SET NULL` was intended — the
record outliving the actor — but the constraint as declared prevents the
deletion outright, so the schema currently expresses two different
intentions. Candidate resolutions, none applied:

| Option | Effect | Cost |
|---|---|---|
| Prohibit user deletion | Make the current behaviour explicit and documented | No deletion path for GDPR-style erasure |
| Soft delete | `users.deleted_at`; rows never removed | Every query must respect the flag |
| Anonymise the actor | `ON DELETE SET NULL`; entry survives without attribution | Loses who acted |
| Retain actor, archive | Copy to an archive table before deletion | More machinery |

This matters before multi-tenancy or any account-deletion feature, and it
is a **production** question — the test suite does not depend on the
answer. The namespace removes only its own audit rows before deleting its
own disposable user, so production retention semantics are untouched
whichever option is later chosen. Regressions assert both the cleanup and
the constraint's current delete rule, so a future change surfaces
deliberately rather than silently.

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

Migrations `0001`–`0014`. `0014` adds the sizing record to `decisions` (see the copy-trading core section). `0007` adds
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

- **No transaction has ever been broadcast to any Solana chain.**
  The complete live path — quote, build, sign, simulate, submit,
  confirm — exists and is unit-tested against stubbed RPC. It has
  never met a real node, on devnet or mainnet.
- Jupiter routing against live liquidity
- The delegated signer signing anything that was actually sent

- **REAL_EXTERNAL_EVENT through the DURABLE path** — 13 REAL_EXTERNAL
  traces exist from 2026-08-19, 2 of which reached a persisted
  decision, but ALL ran through the legacy `handle_wallet_event` path.
  No real WebSocket event has yet traversed the inbox path the runtime
  now uses. The blanket "no real Helius event" claim was stale and is
  corrected in the END-TO-END PIPELINE PROOF section
- Real-wallet ingestion interrupt/resume against live Helius
- Provider timeout and 429 handling against real calls
- Real-external latency: every measured trace is FIXTURE-labelled, not a
  real Helius event
- Real-external correlation: every trace is FIXTURE-labelled; no real
  Helius event has been traced

---

## KNOWN DEFECTS

- ~~12 FIXTURE wallets MONITORING in production~~ — RESOLVED
  2026-08-21. 15 non-evidence wallets (13 FIXTURE, 2 SYNTHETIC)
  deactivated via the maintenance endpoint, non-purge so their
  history is retained and the change is reversible. Listener went
  from 15 subscriptions to 3, all REAL and all CONNECTED.
- `9WzDXwBbmkg8…` is still `DISABLED` in production from the old
  monitoring rule. The code no longer produces that state, but the
  existing row needs a re-ingest to recover.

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

These 67 traces predate the SELL execution boundary, so the `execution`
row above describes entries only. Exits were unmeasured when this table
was produced and are not represented in it.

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
2. **No transaction has ever been broadcast.** Live execution is
   built and tested but unexercised against any chain
3. Jupiter routing has never been contacted; no swap has been quoted
4. No durable queue or worker recovery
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
