# Wallet Autopilot — MASTER STATE

**This is the only current-state document.** Every other `.md` in this
repository is a historical specification. Where they disagree with this
file, this file is correct.

Last updated: 2026-08-19 — Phase G2-B I/L verified; bounded adversarial closure of test/security infrastructure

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
