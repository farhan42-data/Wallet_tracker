# Deploying the backend

`CLAUDE.md` has named Railway as the deployment target since the project
started, and there was no deployment configuration of any kind in the
repository. `railway.json` next to this file is that configuration; this
document is the part a config file cannot express.

## `numReplicas` is 1, and that is a correctness constraint

Not a cost decision, and not a starting point to scale up from. Three
independent things in this system break with a second instance:

**The connection budget.** Supabase's session pooler admits 15 client
connections for the whole project. `core/config.py` sets a hard
application ceiling of 8 with `max_overflow = 0`, leaving 7 for
migrations, `psql` and an operator. Two instances ask for 16 and the
pooler refuses every new connection, including diagnostic ones — this
has already happened once and locked the operators out of their own
database for ten minutes.

**The WebSocket listener.** `RuntimeServiceManager` is a module-level
singleton owning one Helius subscription set. A second instance
subscribes to every monitored wallet a second time, so every observation
arrives twice. The durable inbox de-duplicates on `(wallet_id,
signature)` so nothing is double-traded — but the second instance spends
a connection and a claim attempt on every event to discover that.

**The background loops.** The marker, the monitoring reconciler and the
wallet-intelligence refresher are unfenced: unlike the inbox and
execution workers they hold no lease, because they were written for a
single process. Two of each is duplicated work against the same rows.

The execution worker is the exception — it is generation-fenced and
would be safe. It is the only one.

**If you need more than one instance**, the ordering is: fence the
background loops the way `inbox/claim.py` fences the workers, move the
listener into a single dedicated process, then raise the connection
ceiling — in that order. Raising `numReplicas` first produces a system
that looks like it is working.

## Required environment

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | `postgresql+asyncpg://…`. The session pooler, port 5432. |
| `ENVIRONMENT` | yes | `production`. Anything other than `development` makes the auth gate fail closed. |
| `HELIUS_API_KEY` | yes | Without it the listener does not start; the API still serves and reports the degraded state. |
| `EXECUTION_API_TOKEN` | yes | ≥16 chars. Guards every route that can spend, mint a key or purge evidence. **Outside development, unset means those routes return 503.** |
| `CORS_ORIGINS` | no | The dashboard proxies server-side and is same-origin, so it does not need an entry. Only add origins that call the API directly. |
| `REDIS_URL` | no | Health reporting only today. |

### Live execution — four switches, all deliberate

Leave every one of these unset to deploy safely with execution off.

| Variable | For real trades |
|---|---|
| `TRADING_ENABLED` | `true` |
| `EXECUTION_NETWORK` | `devnet` until a devnet round trip has actually landed |
| `EXECUTION_ALLOW_MAINNET` | `true` — required *in addition* to the network, so one typo cannot move funds |
| `EXECUTION_KEY_ENCRYPTION_KEY` | generate with `python -m app.services.execution.keyvault` |

**`EXECUTION_KEY_ENCRYPTION_KEY` cannot be recovered.** It wraps the
delegated signing key; losing it strands whatever SOL that wallet holds.
Back it up somewhere that is not this platform.

## Migrations run at start

`startCommand` runs `alembic upgrade head` before uvicorn, so a deploy
that ships a migration applies it. This is safe at one replica by
definition — there is no second instance to race.

It also means **a failed migration fails the deploy**, which is the
intended behaviour: serving requests against a schema the code does not
expect is worse than not serving them.

## Health

`/api/health` is the healthcheck path. It reports each component
separately rather than one boolean — database, Redis, the listener, the
inbox/ingestion/execution workers, the marker, the intelligence
refresher, and whether the auth gate is enforced. A deployment where
`auth.enforced` is false is one where `EXECUTION_API_TOKEN` was not set.

## The frontend is a separate service

It needs `BACKEND_ORIGIN` pointing at this service and the same
`EXECUTION_API_TOKEN`, because the browser never calls this API
directly — see `frontend/.env.example`. That also means **this service
does not need public ingress**: only the dashboard has to reach it.
