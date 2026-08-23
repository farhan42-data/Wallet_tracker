# Wallet Autopilot — Session Continuity

Short handoff. `MASTER_STATE.md` is authoritative for detail.

## What this is

Intelligent Solana / Pump.fun wallet replication. Not a blind copy-trader:
it scores wallet skill, evaluates each trade before copying, and applies a
deterministic risk engine that LLMs cannot override. Fails closed.

**Trading is disabled by design.** `TRADING_ENABLED=false` is an absolute
kill switch, `trading_mode` is `OFF`, and LIVE is structurally unreachable
because no reviewed secure signer exists.

## Where implementation stands (2026-08-20)

- git HEAD `a1a71c5`; nothing committed for several phases — the work is
  in the working tree by instruction.
- Local regression: **1774 passed, 0 failed, 217.65s, exit 0**
  (`./scripts/test-local.sh`).
- Repository migration head `0013_ingestion_jobs`.
- **Remote Supabase is at `0007`** — five migrations behind.

## What was just completed

**System integrity & production hardening pass.**

- **Archive:** the generator was NOT broken — the canonical archive is
  245 files with only `.env.example`; the reviewer received a
  working-directory ZIP (44,173 files, 43,904 of them runtime trees).
  Added `scripts/verify_archive.py` to gate ANY archive however
  produced. Two wrong attempts are recorded in `MASTER_STATE.md`.
- **Secrets:** two paths persisted raw exception text into
  `SystemEvent` (served by the activity API). Both now use
  `safe_error()`.
- **Failure taxonomy:** the worker synthesised a `RuntimeError` from
  scrubbed strings, turning a RETRYABLE `ConnectTimeout` into UNKNOWN
  with a reduced budget. `IngestionResult.failure` now carries the
  original exception. This also explains why MUT-B3 initially survived.

**ROTATE THE EXPOSED CREDENTIALS** — database password, Supabase anon
key, Helius API key. Not performed; operator action.

## What must happen next

Remaining P0 work, in the order that unblocks Gate H:

1. **P0-18** — authentication boundary for the control API.
2. **P0-5** — historical pagination cursor taken from the parsed batch.
3. **P0-17** — action granularity.

## Current blockers

- **P0 remote drift.** Supabase is at `0007`; repository head is
  `0013`. `0011` additionally refuses until the duplicate risk events
  are remediated — runbook in `MASTER_STATE.md`, **not executed**.
- **P0-18 OPEN** — unauthenticated control API on `0.0.0.0`.
- **P0-5 OPEN**, **P0-17 OPEN**.
- Gate H **UNPROVEN and blocked**; `events_received: 0`.

## Verification commands

```bash
./scripts/test-local.sh                              # full regression
./scripts/test-local.sh tests/integration/test_inbox_identity.py -q
cd backend && venv/bin/python -m alembic heads       # expect 0010
./scripts/make-archive.sh                            # archive + secret scan
```

Standing constraints: no Helius connection, no Gate H run, no remote
migrations, no commits, no pushes without explicit authorization.
