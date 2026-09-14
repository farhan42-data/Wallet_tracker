"""Application configuration from environment variables.

All secrets come from environment variables — never from source control.
"""

from __future__ import annotations

import os
import sys
from enum import Enum
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings

# ── `.env` MUST REACH os.environ, NOT ONLY Settings ─────────────────
#
# `model_config["env_file"]` below makes pydantic read `.env` when it
# builds `Settings`. It does NOT put those values into `os.environ`.
#
# That distinction was invisible until it bit. The two most sensitive
# secrets in this system are deliberately NOT Settings fields — they are
# read with `os.environ.get()` at the point of use, because a settings
# object gets repr'd into tracebacks and serialised by test fixtures:
#
#     EXECUTION_KEY_ENCRYPTION_KEY   wraps the delegated signing key
#     EXECUTION_API_TOKEN            guards every route that can spend
#
# So a developer following `.env.example` — which tells them to put both
# in `.env` — got a process where neither existed. `key_is_configured()`
# returned False, the signing wallet could not be created, and the
# dashboard reported "EXECUTION_KEY_ENCRYPTION_KEY is not set" for a
# variable that was plainly set in the file in front of them. In
# production it worked, because Railway injects real environment
# variables. Local and deployed behaviour diverged silently.
#
# `override=False` is the load-bearing argument: a real environment
# variable always beats the file. A deployment that sets a value in its
# platform config can never be quietly overridden by a stray `.env` that
# ends up in an image or a mounted volume.
#
# NOT UNDER PYTEST, AND THAT IS NOT A CONVENIENCE.
#
# The suite asserts things like "LIVE is blocked while no signer
# exists", "a reactivation without a provider key is honest" and "the
# trading gate refuses when TRADING_ENABLED is false". Every one of
# those is a statement about a KNOWN environment. Loading a developer's
# real `.env` makes the result depend on whose laptop it ran on: setting
# TRADING_ENABLED=true and a Helius key locally turned 14 of those tests
# red without a line of application code changing, and — far worse — a
# developer whose `.env` happened to disable something could have made
# them pass while the behaviour was broken.
#
# The suite was hermetic before this call existed, by accident: pydantic
# read `.env` into Settings but never into `os.environ`. Making the load
# explicit means the hermeticity has to be explicit too.
if "pytest" not in sys.modules:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"


class TradingMode(str, Enum):
    OFF = "OFF"
    PAPER = "PAPER"
    SHADOW = "SHADOW"
    LIVE = "LIVE"


class Settings(BaseSettings):
    """Central configuration. All values from env vars or .env file."""

    # --- Application ---
    APP_NAME: str = "Wallet Autopilot"
    ENVIRONMENT: Environment = Environment.DEVELOPMENT
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    SECRET_KEY: str = "CHANGE-ME-IN-PRODUCTION"

    # --- CORS ---
    #
    # Explicit origins. This is the production list and it stays explicit;
    # `allow_origins=["*"]` is never used, because with
    # `allow_credentials=True` browsers reject the wildcard anyway and it
    # would hand every site on the internet the same access the dashboard
    # has.
    CORS_ORIGINS: list[str] = ["http://localhost:3000"]

    # Local development only: accept http://localhost:<any port> and
    # http://127.0.0.1:<any port>.
    #
    # Next.js picks the next free port when 3000 is taken, so a developer
    # who happens to have something on 3000 gets served on 3001 and every
    # request is then blocked by CORS. In the browser that failure is a
    # bare `TypeError` from fetch — identical to the backend being down —
    # so the symptom is "cannot reach the backend" and the cause is a port
    # number. Pinning a single dev port makes normal development fail in a
    # way that is actively misleading.
    #
    # Scoped deliberately: loopback hosts only, and forced off outside
    # development by `cors_settings()` below. It is not a wildcard and it
    # cannot become one — a public origin does not match the pattern.
    CORS_ALLOW_LOCALHOST_ANY_PORT: bool = True

    # --- Database (Supabase PostgreSQL) ---
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/wallet_autopilot",
        description="Async PostgreSQL connection string",
    )
    # ── CONNECTION BUDGET — A SAFETY BOUNDARY, NOT A TUNING KNOB ────
    #
    # Supabase's session pooler admits a fixed number of CLIENT
    # connections per tenant and refuses the rest outright:
    #
    #   asyncpg.exceptions.InternalServerError: (EMAXCONNSESSION)
    #   max clients reached in session mode - max clients are limited
    #   to pool_size: 15
    #
    # That 15 is the binding limit. It is NOT `max_connections` (60),
    # and not a role or database limit — both are -1 (unlimited),
    # measured directly on the server.
    #
    # THE INCIDENT. At 20 + 10 overflow one process could ask for 30 —
    # double the cap. Combined with an activity endpoint that briefly
    # used four connections per request, the pooler saturated and
    # refused every new connection for roughly ten minutes, including
    # plain diagnostic queries. The application locked out its own
    # operators.
    #
    # THE BUDGET — FOR ONE APPLICATION PROCESS.
    #   Supavisor client capacity          15   measured: the 16th
    #                                           concurrent client is
    #                                           refused EMAXCONNSESSION
    #   application ceiling (below)         8
    #   reserved headroom                   7   migrations, psql,
    #                                           diagnostics, an operator
    #
    # SINGLE PROCESS ONLY, and that is a property of the architecture,
    # not just of this number. `docker-compose.yml` and the Dockerfile
    # both run `uvicorn app.main:app` with no `--workers`;
    # `RuntimeServiceManager` is a module-level singleton owning a
    # WebSocket listener, so a second instance would duplicate every
    # subscription; and `scripts/gate_h_run.py` refuses to start when it
    # finds a competing `uvicorn app.main`. Running two backends
    # concurrently is NOT supported, and this budget does not reserve
    # room for it — doing so would imply support that does not exist.
    #
    # `max_overflow = 0` is the load-bearing part. Overflow lets a pool
    # BURST past its nominal size under contention, which is precisely
    # the connection storm this budget exists to prevent — a ceiling
    # that can be exceeded is not a ceiling. With 0 the pool is a hard
    # bound: a checkout beyond `pool_size` WAITS, and after
    # `pool_timeout` fails cleanly. Bounded waiting and a clear error
    # are the desired failure mode; silently opening a ninth connection
    # is not.
    #
    # 8 is sized against measured demand, not guessed: after the
    # activity endpoint was returned to one connection per request, the
    # concurrent draw is the two durable workers, the reconciler, the
    # receive boundary, and one connection per in-flight HTTP request.
    #
    # Raise these ONLY together with the pooler's own limit, and only
    # while preserving headroom.
    DATABASE_POOL_SIZE: int = 8
    DATABASE_MAX_OVERFLOW: int = 0

    # Bounded wait for a connection, then a clean failure. Long enough
    # to ride out a slow query on a ~190 ms link; short enough that a
    # saturated pool surfaces as an error instead of a hung request.
    DATABASE_POOL_TIMEOUT: int = 10

    #: The pooler's client capacity. Documented here so the assertion
    #: "the application cannot consume it all" is checkable in a test
    #: rather than living only in a comment.
    SUPAVISOR_CLIENT_CAPACITY: int = 15
    DATABASE_ECHO: bool = False

    # --- Supabase ---
    SUPABASE_URL: Optional[str] = None
    SUPABASE_ANON_KEY: Optional[str] = None
    # Service role key: backend/worker only, NEVER exposed to browser
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None

    # --- Redis ---
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- Solana RPC ---
    SOLANA_RPC_HTTP_URL: str = "https://api.mainnet-beta.solana.com"
    SOLANA_RPC_WS_URL: str = "wss://api.mainnet-beta.solana.com"
    SOLANA_RPC_COMMITMENT: str = "confirmed"

    # --- Data Provider API Keys ---
    HELIUS_API_KEY: Optional[str] = None

    # ── Bounded live-ingestion experiment (Gate H) ──────────────────
    #
    # Empty in normal operation, which leaves subscription behaviour
    # exactly as it was: every MONITORING wallet. Setting it restricts
    # the listener to the named wallet(s) without mutating any
    # tracked_wallets row. See services/runtime/experiment.py.
    LIVE_EXPERIMENT_WALLETS: Optional[str] = None
    LIVE_EXPERIMENT_ALLOW_MULTIPLE: bool = False
    BIRDEYE_API_KEY: Optional[str] = None

    # --- Trading ---
    TRADING_MODE: TradingMode = TradingMode.OFF
    TRADING_ENABLED: bool = False

    # --- Copy-trading capital ---
    #
    # The capital the copy-trading book is sized against, in SOL. It was a
    # module constant of 10.0 in strategy/persistence.py, which made every
    # percentage limit below describe a portfolio ten times the real one.
    # A small account is not a scaled-down large account: fixed Solana
    # costs do not scale, so the limits are calibrated for THIS number.
    COPY_CAPITAL_SOL: float = 1.0

    # SOL held back from position sizing to pay transaction fees and
    # token-account rent. Without it the engine can allocate the entire
    # balance and leave nothing to actually transact with.
    FEE_RESERVE_SOL: float = 0.05

    # --- Risk Limits ---
    #
    # These are the risk engine's VETO ceilings. The sizing engine aims
    # strictly below them (see BASE_POSITION_PCT), so sizing decides and
    # risk vetoes — two stages with one config, never two definitions.
    #
    # Retuned for a ~1 SOL book. At the previous 2% per position a 1 SOL
    # account could stake 0.02 SOL, against ~0.0012 SOL of unavoidable
    # sunk fees — 6% of the position lost to costs before any slippage,
    # and 42% at the COPY_SMALL grade. Those numbers were calibrated for
    # a research book of thousands of dollars.
    MAX_POSITION_PCT: float = 10.0  # % of portfolio per position
    MAX_TOKEN_EXPOSURE_PCT: float = 12.0  # % of portfolio per token
    MAX_TOTAL_EXPOSURE_PCT: float = 60.0  # % of portfolio total
    MAX_DAILY_LOSS_PCT: float = 5.0  # % max daily loss
    MAX_SLIPPAGE_BPS: int = 500  # basis points
    MAX_ENTRY_DEVIATION_PCT: float = 5.0  # % max price deviation from source

    # --- Position sizing (services/strategy/sizing.py) ---
    #
    # Target size for a full-conviction copy, as % of equity. Strictly
    # below MAX_POSITION_PCT so a correctly-sized position never lands on
    # the risk engine's veto boundary.
    BASE_POSITION_PCT: float = 8.0

    # Never stake more SOL on a copy than the source staked itself. A
    # source betting 0.05 SOL is not evidence for a 0.10 SOL position.
    MAX_SOURCE_FRACTION: float = 1.0

    # Our position as a share of OBSERVED traded volume, when prints
    # exist. Replaces a flat "$1000 or veto" floor, which rejected every
    # source buy under 5 SOL — the product's core case.
    MAX_LIQUIDITY_SHARE_PCT: float = 2.0

    # How many independent prints the volume proxy needs before it counts
    # as a depth signal at all. Below this it is treated as UNKNOWN.
    # One print is the source's own trade: capping at a share of it would
    # limit every copy to a fraction of what the source staked, which is
    # the old flat-floor defect reached by a different route.
    MIN_LIQUIDITY_PRINTS: int = 3

    # The conservative cap applied when NO reliable depth signal exists.
    # Unknown liquidity sizes down; it never vetoes and never pretends
    # the data was available.
    UNKNOWN_LIQUIDITY_CAP_PCT: float = 3.0

    # Fixed per-trade Solana costs used for the economic-viability check.
    # Separated because they behave differently: rent is recoverable when
    # the token account is closed, fees are not. Both must be RESERVED;
    # only the sunk part decides whether a position is worth opening.
    EST_SUNK_FEE_SOL: float = 0.0012  # entry + exit, incl. priority fee
    EST_ATA_RENT_SOL: float = 0.00204  # recoverable on account close

    # A position must be large enough that fixed costs do not dominate.
    MIN_VIABLE_NOTIONAL_SOL: float = 0.015
    MAX_FIXED_COST_RATIO: float = 0.10  # sunk cost / notional

    # --- Currency conversion ---
    # RiskContext and the risk thresholds are USD-denominated, while the
    # execution ledger is SOL-denominated (§14). Converting between them
    # requires a rate. This is a CONFIGURED REFERENCE RATE, not a live
    # feed — a real price oracle is still an open dependency, and every
    # converted figure should be read with that in mind.
    SOL_USD_REFERENCE_RATE: float = 200.0

    # --- Wallet Intelligence ---
    MIN_WALLET_SKILL_SCORE: float = 60.0
    MIN_COPY_SCORE: float = 70.0
    HISTORICAL_LOOKBACK_DAYS: int = 90

    # --- Execution ---
    EXECUTION_TIMEOUT_SECONDS: int = 30
    CONFIRMATION_TIMEOUT_SECONDS: int = 60
    MAX_RETRIES: int = 3

    # ── LIVE EXECUTION — two independent switches, both required ────
    #
    # `TRADING_ENABLED` above is the deployment kill switch for
    # execution of ANY kind, including paper. These two are narrower and
    # are about real money specifically.
    #
    # EXECUTION_NETWORK selects the chain. Default devnet, so the first
    # transaction this system ever sends cannot be a mainnet one by
    # omission. The network is also stored on every execution row, so a
    # devnet-verified history can never later be read as mainnet
    # evidence.
    EXECUTION_NETWORK: str = "devnet"

    # EXECUTION_ALLOW_MAINNET is a SEPARATE, deliberate act.
    #
    # Setting EXECUTION_NETWORK=mainnet-beta alone is not enough: both
    # must agree before a mainnet transaction can be built. One
    # variable would mean a single typo, a copied .env, or a careless
    # export moves real funds. Two means the operator stated the
    # intention twice, in two different words.
    #
    # `live_execution_supported()` is the one function that reads them
    # together; nothing else may re-derive the answer.
    EXECUTION_ALLOW_MAINNET: bool = False

    # ── EVM (Robinhood Chain) execution — the SAME two-switch rule ──
    #
    # A deliberate SECOND pair, not a reuse of the Solana switches above.
    # Keys and balances are per-chain; a single "allow mainnet" flag
    # shared across chains is exactly the crossing `require_network`
    # exists to forbid. EXECUTION_EVM_NETWORK selects testnet (chain
    # 46630) or mainnet (4663); it defaults to testnet so the first EVM
    # transaction this system ever sends cannot be a mainnet one by
    # omission. EXECUTION_EVM_ALLOW_MAINNET is the separate, deliberate
    # act — both must agree before an EVM mainnet transaction is signed.
    # `execution/evm_network.py` is the one place that reads them.
    EXECUTION_EVM_NETWORK: str = "testnet"
    EXECUTION_EVM_ALLOW_MAINNET: bool = False

    #: Devnet RPC. Kept separate from SOLANA_RPC_HTTP_URL rather than
    #: overwriting it, because monitoring reads mainnet history while
    #: execution may be pointed at devnet — they are different questions
    #: about different chains and must not share one setting.
    SOLANA_DEVNET_RPC_URL: str = "https://api.devnet.solana.com"

    # --- Which chain this deployment trades ---
    #
    # SOLANA or ROBINHOOD. Selects the listener, the data provider and
    # the address validator together, through `blockchain/chains.py`.
    #
    # It does NOT retroactively relabel wallets: `tracked_wallets.chain`
    # records where each address actually lives, and the reconciler
    # subscribes only those matching this value. Wallets on the other
    # chain stay in the database, keep their history, and are simply not
    # watched — which is the honest behaviour, since their addresses do
    # not exist on the active chain.
    ACTIVE_CHAIN: str = "SOLANA"

    # --- Robinhood Chain (EVM) ---
    #
    # Empty by default, which selects the PUBLIC endpoints in
    # `blockchain/evm_rpc.py`. Those work without a key and are
    # documented by the chain as rate-limited and not for production, so
    # a real deployment sets these to a provider URL.
    #
    # The WebSocket is the one that changes behaviour rather than just
    # speed: unset, the listener polls; set, it uses `eth_subscribe` and
    # detection becomes push. Note that the chain's own documented
    # `wss://feed.*.chain.robinhood.com` is an Arbitrum SEQUENCER FEED
    # and must NOT be used here — it does not speak JSON-RPC, so a
    # listener pointed at it would connect, report healthy, and never
    # detect a trade.
    ROBINHOOD_RPC_URL: str = ""
    ROBINHOOD_WS_URL: str = ""
    # Where `eth_getLogs` RANGE queries go — wallet history, the
    # listener's completeness sweep, and pool discovery. Empty selects the
    # public node, and that default is deliberate: Alchemy's FREE tier
    # refuses any `eth_getLogs` wider than 10 blocks (about one second of
    # this chain), so pointing range queries at ROBINHOOD_RPC_URL on that
    # plan made every one of them fail. Set this to the Alchemy URL only
    # on a plan that lifts the limit.
    ROBINHOOD_LOGS_RPC_URL: str = ""

    # --- Swap routing (Jupiter) ---
    #
    # `quote-api.jup.ag/v6` was retired and no longer resolves — a
    # request to it fails at the connection, not with an HTTP error.
    # Everything that depends on a route quote failed silently-ish as a
    # result: every open position marked `UNKNOWN_ROUTER_UNAVAILABLE`,
    # so the dashboard showed no current value and no unrealised P&L on
    # any of them, and the honest "could not be priced" note made that
    # look like an intentional limitation rather than a dead URL.
    #
    # Verified directly against a real held token
    # (6ZoSxWMinhAyTsPiCu119G71QoCaHZKAANxpnYWrpump): the old host
    # returns no connection at all, the current one returns a routed
    # quote.
    #
    # The client appends `/quote` and `/swap`, and both exist under this
    # base, so this one value fixes marking AND live swap building. The
    # response shape is unchanged, so nothing downstream had to move.
    JUPITER_QUOTE_URL: str = "https://lite-api.jup.ag/swap/v1"
    #: Slippage we authorise on a swap, in basis points. Distinct from
    #: MAX_SLIPPAGE_BPS, which is the risk engine's VETO ceiling on
    #: *estimated* slippage. This one is a value we hand to the router,
    #: so a fill worse than this fails on-chain rather than filling at
    #: any price.
    SWAP_SLIPPAGE_BPS: int = 300
    #: Priority fee, in micro-lamports per compute unit. Meme-coin
    #: entries are latency-sensitive and a transaction that never lands
    #: is a worse outcome than one that paid a few thousand lamports.
    SWAP_PRIORITY_FEE_MICROLAMPORTS: int = 100_000
    #: How long to poll for confirmation before treating the outcome as
    #: UNKNOWN. UNKNOWN is never converted to FAILED: an unconfirmed
    #: signature may still land, and recording it as failed would invite
    #: a duplicate buy.
    SWAP_CONFIRM_TIMEOUT_SECONDS: int = 90

    # ── Hard caps on live execution, independent of strategy ────────
    #
    # The sizing engine already bounds a position as a share of equity.
    # These are absolute SOL ceilings that do not scale with anything,
    # so a bug in equity accounting cannot authorise a large trade.
    LIVE_MAX_NOTIONAL_SOL: float = 0.25
    LIVE_MAX_TRADES_PER_DAY: int = 20

    # --- Mark to market ---
    #: How often open positions are re-priced. Marks are a reporting
    #: concern, not a trading input — nothing in the decision path reads
    #: a mark — so this is deliberately unhurried.
    MARK_INTERVAL_SECONDS: int = 60

    # --- Source-wallet intelligence refresh ---
    #: How often `wallet_trades` and `WalletMetrics` are rebuilt for
    #: MONITORING wallets that have seen new evidence.
    #:
    #: Unlike a mark, this IS a trading input: the live decision snapshot
    #: is built from `wallet_trades`, so a wallet that has not been
    #: re-analysed is scored on its history as of ingestion. 60s keeps it
    #: close to current without rebuilding the same rows repeatedly —
    #: only wallets with newer evidence are touched at all.
    WALLET_REFRESH_INTERVAL_SECONDS: int = 60

    # --- Backtest ---
    DEFAULT_INITIAL_CAPITAL: float = 1000.0
    DEFAULT_LATENCY_SECONDS: float = 2.0
    DEFAULT_SLIPPAGE_BPS: int = 100

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
        "extra": "ignore",  # Ignore unknown env vars (e.g. NEXT_PUBLIC_*)
    }


settings = Settings()


#: Loopback origins on any port, http only. Anchored at both ends so a
#: host merely CONTAINING "localhost" — say `http://localhost.evil.com` —
#: cannot match.
LOCALHOST_ORIGIN_REGEX = r"^http://(localhost|127\.0\.0\.1)(:\d+)?$"


def cors_settings() -> dict:
    """Keyword arguments for CORSMiddleware. One place, one decision.

    The explicit list always applies. The loopback pattern is added only
    in development, so a production deployment cannot inherit a
    permissive dev convenience by forgetting to unset an env var — the
    environment decides, not the operator's memory.
    """
    kwargs = {
        "allow_origins": list(settings.CORS_ORIGINS),
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
        # So a browser can read the marker that distinguishes a
        # structured application error from a proxy/gateway page.
        "expose_headers": ["x-wallet-autopilot-error"],
    }

    if (
        settings.CORS_ALLOW_LOCALHOST_ANY_PORT
        and settings.ENVIRONMENT is not Environment.PRODUCTION
    ):
        kwargs["allow_origin_regex"] = LOCALHOST_ORIGIN_REGEX

    return kwargs
