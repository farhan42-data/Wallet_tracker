# Wallet Autopilot — Project Continuity

Current state for the next session. Supersedes any earlier continuity
notes; where this disagrees with an older document, `MASTER_STATE.md` is
the authority and this file is the short orientation.

---

## 1. What this is

An intelligent wallet-replication system for Solana / Pump.fun. It
analyses wallet skill, evaluates each trade before copying, and manages
risk deterministically. It is **not** a blind copy-trader.

Backend: Python 3.9, FastAPI, async SQLAlchemy, Alembic.
Frontend: Next.js 14, TypeScript, Tailwind.
Databases: local development (`:5432`), local disposable test (`:5433`),
Supabase (acceptance / migrations / live only).

---

## 2. Where the project actually is

| Gate | Status |
|---|---|
| A–F | PASS |
| **G** Real-wallet ingestion proof | **UNPROVEN** |
| **H** Real Helius event | **UNPROVEN** — `events_received: 0` |
| I Per-stage latency | PASS |
| J Tenant context | PARTIAL — a single-tenant seam, **not** authentication |
| K Frontend reality audit | NOT_STARTED |
| L Correlation ID | PASS |

Trading is disabled by design. All Phase E/F research results remain
WITHDRAWN. Every trace in the system is FIXTURE-labelled; no real Helius
event has ever traversed the pipeline.

---

## 3. Test infrastructure (the last several phases)

The regression suite used to run against remote Supabase: 27–50 minutes,
with dropped connections and statement timeouts that never reproduced in
isolation. It now runs locally.

    ./scripts/test-local.sh          # the ordinary regression

- **1349 tests, ~110s**, twice consecutively from a reset database, zero
  residue verified by query, clean under `-W error::DeprecationWarning`.
- Local test database: PostgreSQL 16.15 at
  `127.0.0.1:5433/wallet_autopilot_test`, disposable, tmpfs, dropped and
  recreated each run. Container stays warm.
- Schema: `Base.metadata.create_all` then a real `alembic upgrade head`
  (migration `0001` records that the base tables predate Alembic, so the
  chain cannot build an empty database on its own). The bootstrap asserts
  `ix_decisions_wallet_id` exists, because an earlier `stamp` silently
  skipped it.
- Isolation: every integration test owns a `TestNamespace` — its own
  user, wallet address and signatures — and one cascading delete removes
  exactly its rows. `audit_logs` does not cascade, so the namespace
  removes its own audit rows first.
- Concurrency: `scripts/testlock.py` serialises whole runner invocations
  (one `O_CREAT|O_EXCL` write carrying the owner PID).

### Safety boundaries

    connect  →  127.0.0.1:5433/wallet_autopilot_test   (only)
    DROP     →  127.0.0.1:5433/wallet_autopilot_test   (only)

Two separate validators. The destructive one reads **no environment
variable**, so no flag can widen it. `localhost` is refused everywhere:
it is a name a resolver controls, and the suite writes.

Remote access has one door: `scripts/test-supabase.sh` under
`WALLET_AUTOPILOT_ACCEPTANCE=1`, running only
`tests/acceptance/test_remote_readonly.py` (SELECT-only, verified from
the parsed SQL). Identity is host-bound — the DSN's project reference
must match `SUPABASE_URL` **and** the host must be Supabase's. Writes
need a second opt-in plus a per-file allowlist that is currently empty.

Archives come only from `./scripts/make-archive.sh`. It builds from
`git archive HEAD`, excludes every path component beginning with `.env`
(files and directories) except `.env.example`, and content-scans members
for secrets under innocent filenames — streaming large ones rather than
skipping them — in line-aligned windows, so a credential literal cannot
be split across a window boundary whatever its length. A value counts as a placeholder only by explicit form
(exact known value, template slot, template prefix, dotted attribute
path); it is never dismissed for merely containing a word like `fake` or
`example`, which previously let real credentials through. The scanner is extracted from HEAD, not the working tree; its
interpreter is an absolute path inside the repository with no PATH
fallback. All three were bypasses — environment variable, working-tree
source, and a fake `python3` earlier in PATH. Building an archive
therefore requires `backend/venv`; without it the script refuses rather
than producing something unverified.
`.gitignore` now matches the same policy, so what cannot ship also cannot
be committed.

**Two artifacts, only one shareable.** `./scripts/make-archive.sh`
produces the distributable archive — verified against the current
committed tree to contain no `.env*` except `.env.example`, no `venv`,
`node_modules`, `__MACOSX` or `.git`, no key material, with exec bits
preserved. (`e273eb4` is where the interpreter-pinning evidence was
produced; `0138388` hardened placeholder detection. Archive claims here
refer to the current HEAD.) A ZIP of
the working directory is **not** that: it captures `.env`,
`backend/.env`, `venv/`, `node_modules/` and `.git/`, and must never be
shared. Every ZIP reviewed during these phases was a working copy, which
is why `.env` kept appearing in them.

---

## 4. What to do next

**Gate H — a real Helius event.** The provenance boundary is structural,
not documentary. `REAL_EXTERNAL` is granted only when the event carries a
module-private capability object held by `BlockchainListener`; a
caller-supplied string cannot forge it, and a claimed `REAL_EXTERNAL`
without the capability is downgraded to `UNKNOWN`. `events_received`
counts only notifications attributable to an active subscription, so an
unknown subscription can neither raise the number nor produce a
`REAL_EXTERNAL` event with no wallet.

What is missing is an actual event. Until one arrives, `events_received`
stays 0 and H stays UNPROVEN — the code being correct is not evidence.

Do not start Gate H until the current infrastructure phase is signed off.

---

## 5. Open decisions and accepted risks

- **`audit_logs.user_id` retention on user deletion** — unresolved
  product decision. The FK is `NO ACTION` while `user_id` is nullable, so
  the schema expresses two intentions and deleting a user with audit rows
  raises `ForeignKeyViolation`. Blocks account deletion and multi-tenancy.
- P2 items are listed in `MASTER_STATE.md` and are not blocking.

---

## 6. Rules for future sessions

1. Never claim a gate PASS from code inspection; produce persisted
   evidence.
2. Never call a partial or failed regression a PASS.
3. Never let a fixture count as proof the live path works.
4. Do not change strategy, risk, scoring, portfolio accounting, price
   causality or research semantics during infrastructure work.
5. Reproduce a defect before fixing it, and prove the test would have
   caught the old behaviour.
