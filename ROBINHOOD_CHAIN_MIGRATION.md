# Robinhood Chain Migration Plan

Porting Wallet Autopilot from Solana to Robinhood Chain (EVM, chain ID
**4663**), and the token design that sits on top of it.

Written against the codebase as it stands at `95e16a2`. Every number
below was measured, not estimated — the commands are given so they can
be re-run when they go stale.

---

## 1. Why this is worth doing

Robinhood Chain mainnet launched **1 July 2026**. The relevant fact is
not that it settles tokenised stocks — it is what actually trades there:

- **Memecoins drive the majority of network activity**, not stock tokens.
- Pons has been doing roughly **$500M/day** in memecoin volume and
  reportedly out-earning Solana's pump.fun on fees since 29 August 2026.
- The chain is **permissionless** — anyone deploys. Launchpads include
  hood.fun, RobinPad, Pons and Uniswap's Pools.trade.
- Uniswap v2/v3/v4 and UniswapX are live as the house AMM.

That matters because this system is not a generic trading bot. It is
calibrated for exactly this: fresh permissionless mints, thin early
liquidity, fat-tailed returns, wallets that hold losers forever. The
same market structure now exists on an EVM chain with better tooling.

**This is the same product on a different chain, not a different
product.** That was not obvious — an earlier reading of "Robinhood
Chain is for tokenised equities" suggested a different asset class
entirely, which would have made the intelligence layer worthless. The
research says otherwise.

---

## 2. The seam: what moves, what is rewritten, what must be re-earned

### 2.1 Ports unchanged — the hard, valuable part

None of this is chain-aware. It is also the part that took the longest
to get right and is the actual intellectual property:

| Component | Why it is portable |
|---|---|
| Durable inbox (`inbox/`) | Leases, generation fences, idempotency. Operates on `(wallet, signature)` strings — it does not care what produced them. |
| Decision engine (`decision/`) | Scores a wallet from its own trade history. Chain-neutral by construction. |
| Position sizing (`strategy/sizing.py`) | Works in **float native units** and percentages. See §2.3 — this is the finding that makes the migration tractable. |
| Source conviction (`strategy/source_conviction.py`) | Compares a trade to that wallet's own median. Pure arithmetic. |
| Risk ladder (`risk/`) | Percentage caps on exposure, liquidity share, position size. |
| Paper execution, positions, P&L | Ledger arithmetic. |
| Dashboard, activity feed, traces | Reads rows. |
| Restart safety, reconciler | Operates on database state. |

### 2.2 Must be rewritten — the bottom third

Measured with `wc -l`:

| File | Lines | Becomes |
|---|---|---|
| `blockchain/listener.py` | 650 | `eth_subscribe` logs, or a Bitquery decoded stream |
| `execution/rpc.py` | 403 | JSON-RPC → EVM (`eth_getBalance`, `eth_call`) |
| `blockchain/helius_provider.py` | 370 | Alchemy / Bitquery provider |
| `execution/jupiter.py` | 305 | Uniswap v4 routing + UniswapX |
| `blockchain/providers.py` | 210 | Chain-neutral interfaces (§3) |
| `execution/network.py` | 189 | Chain IDs 4663 / 46630 |
| `execution/signer.py` | 141 | ed25519 → secp256k1, EIP-1559 |
| `wallets/provenance.py` | 108 | base58 → `0x` + 40 hex validation |

**~2,376 lines.** Substantial, but bounded and well-isolated — these are
already the files behind the provider interfaces.

### 2.3 The decimals question, and why it is not the disaster it looks like

SOL has 9 decimals; ETH has 18. The instinct is that this poisons every
monetary field in the system. It does not, and the difference between
those two readings is the difference between a two-week migration and a
two-month one.

```bash
# Files that merely NAME things _sol
grep -rl '_sol\b' app/ --include='*.py' | wc -l          # 61

# Files that actually CONVERT raw <-> native units
grep -rl 'LAMPORTS_PER_SOL\|1_000_000_000\|1e9' app/ --include='*.py'   # 7
```

**61 files name things `_sol`. Only 7 convert.**

The reason is that `ParsedTransaction.value_sol` is a `float` holding
*native units* — `0.5` meaning half a SOL, never `500000000` lamports.
A float in native units is **decimals-agnostic**: 0.5 ETH flows through
sizing, risk and P&L identically to 0.5 SOL. Nothing downstream of the
provider boundary knows or cares.

So the correctness work is confined to seven files:

```
app/services/blockchain/helius_provider.py    raw balance / 1e9
app/services/execution/jupiter.py             LAMPORTS_PER_SOL
app/services/execution/rpc.py                 LAMPORTS_PER_SOL
app/services/execution/marker.py              via jupiter constant
app/services/execution/live.py                via jupiter constant
app/services/wallets/holdings.py              balance display
app/models/execution_wallet.py                balance display
```

**DO NOT rename `_sol` to `_eth` as part of this migration.** It is
1,373 edit sites across money-handling code, it changes no behaviour,
and it would bury the seven real changes in noise no reviewer could see
past. Rename later, alone, mechanically, with tests green before and
after — or define `_sol` to mean "native units" in one comment and leave
it.

### 2.4 Must be re-earned — not ported

| Thing | Why |
|---|---|
| Scoring weights | Different chain, different traders, different behaviour. The methodology transfers; the numbers do not. |
| **The `FILTER_HURT` finding** | That result came from Solana memecoin return distributions. It must be re-run on Robinhood Chain data before any claim is made about it. |
| Liquidity proxy thresholds | Uniswap v4 pools expose real reserves — **better data than Solana ever gave us.** The conservative unknown-liquidity cap may be replaceable with an actual depth read. |
| `tokens/scope.py` deny list | Solana mint addresses. Needs the EVM equivalents (USDC, USDT, WETH, stock tokens). |

Note the third row is an *upgrade*. On Solana, `liquidity_proxy_sol`
sums observed swap prints because pool depth was not reliably available;
the module says so plainly. On an EVM chain with Uniswap v4, depth is a
contract call away. The risk engine gets to stop guessing.

---

## 3. The chain-neutral seam

`providers.py` already declares four ABCs and claims to be "normalized".
It is not — the model has Solana in its field names:

```python
class ParsedTransaction:
    """Normalized transaction from any blockchain data provider."""
    signature: str      # EVM: transaction hash
    slot: int           # EVM: block number
    fee_sol: float      # SOL, in the name
    value_sol: float    # SOL again
    program_id: str     # EVM: contract address
```

An abstraction with one implementation is shaped around that
implementation. Making it real is Phase 0, and it is worth doing even if
the migration stops there.

**Target model** — same shape, chain-neutral names, with the old names
retained as properties so nothing downstream breaks on day one:

```python
@dataclass
class ParsedTransaction:
    tx_id: str              # Solana signature | EVM tx hash
    block_number: int       # slot | block number
    block_time: datetime
    success: bool
    fee_native: float       # float, NATIVE UNITS, decimals-agnostic
    transaction_type: str
    is_swap: bool
    token_in_address: str | None
    token_in_amount: float | None
    token_out_address: str | None
    token_out_amount: float | None
    value_native: float | None
    venue: str | None       # dex: PUMP_AMM | UNISWAP_V4
    pool_address: str | None
    raw_data: dict | None

    # Compatibility shims. Deleted once callers migrate; present so the
    # rename is not a flag-day change across 61 files.
    @property
    def signature(self) -> str: return self.tx_id
    @property
    def value_sol(self) -> float | None: return self.value_native
    @property
    def fee_sol(self) -> float: return self.fee_native
```

The native-address type also needs a home: base58 (32–44 chars) vs
`0x` + 40 hex. `wallets/provenance.py` validates addresses in one place,
which is why that file is only 108 lines to change.

---

## 4. Implementation phases

Each phase has an **acceptance gate**. A phase is not done because the
code compiles — it is done when the gate is demonstrated with runtime
evidence. This mirrors how the Solana loop was proven: real transactions
through the production path, not fixtures.

### Phase 0 — Make the abstraction real *(no behaviour change)*

Introduce the chain-neutral `ParsedTransaction`, `ChainAddress`
validation, and a `Chain` enum (`SOLANA`, `ROBINHOOD`). Keep the Solana
provider as the only implementation.

**Gate:** all 2,168 tests pass, unchanged. Nothing about Solana
behaviour differs. If any test needed editing, the seam is wrong.

### Phase 1 — Read-only EVM provider *(testnet, chain 46630)*

Implement `RobinhoodProvider` against Alchemy: `get_transaction`,
`get_wallet_transactions`, `validate_address`,
`get_wallet_token_balances`. No listener, no signing, no writes.

**Gate:** fetch a known Robinhood Chain testnet transaction and produce a
correct `ParsedTransaction`, compared field-by-field against the block
explorer.

### Phase 2 — The parser

Solana gives enriched swaps from Helius. EVM does not: a swap is an
ERC-20 `Transfer` log paired with a Uniswap `Swap` log **in the same
transaction receipt**. Classification is by matching those logs.

Two viable sources:
- **Bitquery** — streams *decoded* DEX trades over WebSocket, sub-second.
  Closest analogue to Helius; smallest rewrite.
- **Alchemy + own decoding** — more work, fewer dependencies, no
  third-party in the hot path.

Start with Bitquery to get the loop working, keep own-decoding behind the
same interface as the hedge.

**Gate:** 20 real Robinhood Chain swaps parsed with correct direction
(BUY/SELL), token, amount and native value — verified against the
explorer. Direction correctness is the one that silently ruins
everything downstream; it gets its own test file.

### Phase 3 — The listener

`eth_subscribe` to logs filtered on the watched wallet, or the Bitquery
stream. Must preserve the existing durability contract: the receive
boundary does one indexed INSERT and returns; everything else happens in
a worker under a lease and a fence.

**Gate:** a live testnet swap from a watched wallet appears in
`event_observations` within seconds, is claimed, parsed and reaches a
decision. Restart mid-flight and prove nothing is lost or duplicated —
the same Test F and Test G that proved the Solana loop.

### Phase 4 — Paper trading on Robinhood Chain

No new execution code. The paper executor is chain-neutral; it needs a
price and a quantity, both of which Phase 2 provides.

**Gate:** the full lifecycle on real Robinhood Chain mainnet data —
source BUY → decision → paper fill → position → source SELL → mirrored
exit → dashboard. This is the Solana Test D/E, re-run on the new chain.

### Phase 5 — Routing and quotes

Replace `jupiter.py` with Uniswap v4 quoting. Also fixes the portfolio
marker, which needs an exit quote to value open positions.

**Gate:** every open paper position gets a real mark from a Uniswap
quote — `positions_marked` equals open positions, zero errors. Exactly
the metric that exposed the dead Jupiter URL on Solana.

### Phase 6 — The signer *(the dangerous one)*

secp256k1 instead of ed25519, EIP-1559 transaction construction, nonce
management, gas estimation. The custody model is unchanged — a delegated
key, AES-256-GCM at rest, plaintext confined to one function body.

Two EVM-specific hazards with no Solana equivalent:

- **Nonce management.** EVM transactions are strictly ordered per
  account. Two concurrent sends with the same nonce means one is
  dropped; a gap means everything after it stalls. The existing
  execution queue is generation-fenced and single-worker, which is the
  right shape — but nonce allocation must be inside that fence.
- **Approvals.** ERC-20 requires an `approve` before a router can spend.
  This has no Solana analogue and is a second transaction, a second
  failure mode, and a standing allowance that must be bounded rather
  than infinite.

**Gate:** a testnet swap signed, submitted and confirmed, with the
signature recorded **before** broadcast — the same crash-safety property
migration `0017` added for Solana. Plus a deliberate kill -9 between
sign and send, proving recovery resolves it.

### Phase 7 — Live, small

Mainnet, real funds, capped hard. Two independent switches as today
(`TRADING_ENABLED` and an explicit mainnet allow), plus a funded
delegated wallet.

**Gate:** ten consecutive copies executed and exited correctly with a
working balance small enough that total loss is acceptable. Only then
does the cap come off.

### Phase 8 — Recalibration

Re-run the wallet-intelligence work on Robinhood Chain history. Re-run
the filter study. **Do not carry the Solana `FILTER_HURT` conclusion
across** — it may hold, it may reverse, and asserting either without
data would be the exact failure mode this project has repeatedly had to
correct.

---

## 5. Effort and sequencing

| Phase | Nature | Risk |
|---|---|---|
| 0 — seam | Mechanical refactor | Low |
| 1 — provider | New code, read-only | Low |
| 2 — parser | New code, correctness-critical | **High** |
| 3 — listener | New code, durability-critical | Medium |
| 4 — paper | Config + wiring | Low |
| 5 — routing | New code | Medium |
| 6 — signer | New code, money-critical | **High** |
| 7 — live | Operations | **High** |
| 8 — recalibration | Research | Medium |

Phases 0–4 deliver a **fully working paper copy-trader on Robinhood
Chain** and touch no signing code. That is the honest milestone to aim
for first: it proves the thesis end to end with zero funds at risk.

---

## 6. Token design

Separate from the engineering, and dependent on it: a token with no
working product is a promise, and this product is not yet live on the
target chain.

### 6.1 The honest constraint first

**A token whose value derives from a business's revenue is, in many
jurisdictions, a security.** Burn-from-revenue and fee-sharing are the
two mechanics most likely to attract that classification, and they are
exactly the two below. Robinhood Chain's association with a regulated
US broker makes this *more* scrutinised, not less.

This is not a reason not to do it. It is a reason to have counsel review
the mechanics **before** they are written into an immutable contract,
because the contract is the part you cannot revise later.

### 6.2 Utility that is actually utility

Most trading-bot tokens claim "holders get access", which is a
subscription with extra steps and no reason to hold rather than rent.
Utility worth designing:

| Mechanism | What it does | Why it holds |
|---|---|---|
| **Fee tiers** | Performance fee scales down with tokens held | Directly reduces cost for active users — the people who generate revenue |
| **Copy-slot capacity** | Number of wallets monitored simultaneously scales with holdings | Ties demand to actual usage intensity |
| **Priority execution** | Higher tiers get queue priority when several copies compete for the same block | Real and measurable on a chain with block-space contention |
| **Strategy publishing** | Stake to publish a wallet-selection strategy; earn a share of fees from followers; slashed for misrepresentation | Creates a supply side, not just demand |

The fourth is the only one that makes the token a *market* rather than a
discount card, and it is also the one with the most regulatory exposure.
Design it last, ship it separately.

### 6.3 Burn mechanism

Burn from **realised protocol revenue**, never from emissions:

```
performance fee on profitable copies (e.g. 10% of realised gains)
  → 50% treasury (operations, infrastructure, Alchemy/Bitquery costs)
  → 50% buy-and-burn, executed on-chain, publicly verifiable
```

Three rules that separate a real burn from theatre:

1. **Burn only from revenue that actually happened.** A burn funded by
   selling treasury tokens is a transfer dressed as a sink.
2. **Burn on profit, not volume.** A volume-based burn pays you to
   generate churn, and this system's entire premise is that *most copied
   trades lose* — the `FILTER_HURT` finding is the in-house proof.
   Charging on realised gains aligns the token with the only outcome
   that matters.
3. **Publish the transaction.** Every burn on-chain, linked from the
   dashboard, with the revenue figure it came from. The dashboard
   already refuses to fabricate a number; the token should inherit that.

### 6.4 The flywheel, and where it breaks

```
more users → more copied volume → more performance fees
     ↑                                      ↓
holders hold ← supply shrinks ← buy-and-burn
     ↑                                      ↓
better fee tiers ←──────────── more capital funds better infrastructure
                               (faster detection = better fills)
```

The loop is real, but it turns **only if the product makes users money
after fees**. Every step is downstream of "copies are profitable".

Where it breaks, stated plainly because a plan that only describes the
happy path is marketing:

- **If copying is unprofitable net of fees, there is no revenue, no burn
  and no flywheel** — just a token whose price is the story about it.
  The `FILTER_HURT` finding means this is a live risk, not a theoretical
  one.
- **Latency is competitive.** Copy-trading is a race. If other bots
  detect and fill faster, we buy their exits. Detection speed becomes a
  product requirement, not an optimisation.
- **Capacity is finite.** A strategy that works with $100k of follower
  capital may not with $10M — the system's own liquidity-share cap
  exists because size moves thin markets. Growth degrades returns, which
  is a flywheel running backwards.
- **Reflexivity.** If the token pumps and users buy it for fee tiers,
  revenue rises on speculation rather than trading performance, which
  looks identical to product-market fit right up until it stops.

### 6.5 Sequencing

Ship the product first. Specifically:

1. Phases 0–4 complete — paper copy-trading live on Robinhood Chain
2. Phase 7 — a real track record with real funds, however small
3. **Then** the token, with the fee mechanism already proven to collect

Launching the token before Phase 7 means launching on a thesis. Doing it
after means launching on a track record — and the track record is the
only thing that makes the utility above worth anything.

---

## 7. Open questions

Things that must be answered before Phase 6, which cannot be settled
from the codebase:

1. **Terms of service.** Does Robinhood Chain's ToS permit unattended
   automated trading by third-party software? A regulated broker's chain
   may have constraints a permissionless L2 usually does not.
2. **Gas economics.** Copy-trading fires many small transactions. At L2
   gas prices, what is the minimum viable position size? This directly
   sets `MIN_VIABLE_NOTIONAL` — on Solana it is 0.015 SOL against
   ~0.0012 SOL of sunk fees, and that ratio must be re-derived.
3. **MEV.** EVM has a public mempool and sandwich attacks; Solana's
   dynamics differ. Does execution need private-order-flow protection
   (UniswapX, a private relay) from day one rather than as a later
   optimisation?
4. **Data provider dependency.** Bitquery is the fastest path and a
   third party in the hot path. Acceptable to start, but the own-decoding
   fallback should exist behind the same interface before live trading.

---

## 8. Status

Nothing in this document is implemented. The Solana system remains the
working one, verified end to end in paper mode.

**Next action:** Phase 0 — make the abstraction real, with all 2,168
tests still passing and Solana behaviour unchanged. That is valuable on
its own merits and commits to nothing.

**Sources:** [Robinhood newsroom](https://robinhood.com/us/en/newsroom/robinhood-accelerates-global-expansion-robinhood-chain-mainnet-stock-tokens-agentic-trading/) ·
[Robinhood Chain docs](https://docs.robinhood.com/chain/connecting) ·
[Alchemy RPC](https://www.alchemy.com/rpc/robinhood) ·
[Uniswap on Robinhood Chain](https://blog.uniswap.org/robinhood-chain-is-live) ·
[Bitquery](https://bitquery.io/blockchains/robinhood-chain-api) ·
[The Defiant](https://thedefiant.io/news/defi/uniswaps-new-launchpad-out-launched-pons-on-its-first-day-on-robinhood-chain) ·
[CertiK](https://www.certik.com/blog/robinhood-chain-onchain-capital-market)
