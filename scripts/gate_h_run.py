"""Bounded live-ingestion experiment for Gate H.

Proves ONE thing: that a genuine external Helius event traverses the real
ingestion path and is recorded with REAL_EXTERNAL provenance. Nothing
else. No strategy, no execution, no orders.

Why a dedicated runner rather than `uvicorn app.main:app`: the application
starts an indefinite listener that subscribes every MONITORING wallet —
seventeen today, fourteen of them fixtures. A first contact with a live
provider should be one wallet, one subscription, and must end by itself.

It terminates on the FIRST of: an accepted event, the timeout, or a
signal. There is no path that leaves a listener running, and no flag that
converts it into one — the stop conditions are structural, not optional.

Every preflight check runs BEFORE the socket opens. If any fails, no
connection is made.

    python3 scripts/gate_h_run.py --target <ADDRESS> --timeout 900

The address is supplied at runtime and never stored in source.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

#: Execution-side tables. ANY change fails the run: this experiment is
#: ingestion only, and a changed row here means the execution boundary
#: leaked.
EXECUTION_TABLES = (
    "signals", "decisions", "risk_events",
    "trade_intents", "paper_orders", "paper_positions",
)

#: Observation tables. These are expected to grow.
OBSERVATION_TABLES = ("wallet_transactions", "system_events", "pipeline_traces")

CONTEXT_TABLES = ("users", "tracked_wallets")


class PreflightFailure(RuntimeError):
    """A check failed before any connection was attempted."""


def _log(message: str) -> None:
    print(f"[gate-h] {message}", flush=True)


async def _counts(engine, tables) -> dict:
    from sqlalchemy import text

    out = {}
    async with engine.connect() as conn:
        for table in tables:
            out[table] = (await conn.execute(
                text(f"SELECT count(*) FROM {table}")
            )).scalar()
    return out


async def preflight(target: str) -> dict:
    """Every check that must pass before the socket opens."""
    from sqlalchemy import text
    # One-off runner: NullPool, so this experiment cannot reserve a
    # slice of the pooler's 15-client budget while it waits for an
    # event. See app/core/database.diagnostic_engine.
    from app.core.database import diagnostic_engine

    from app.core.config import settings
    from app.core.logging import redact_url
    from app.services.runtime import experiment

    _log("preflight starting — no connection will be opened until all pass")

    # 1 — trading must be off. Ingestion only.
    if str(getattr(settings.TRADING_MODE, "value", settings.TRADING_MODE)) != "OFF":
        raise PreflightFailure(
            f"TRADING_MODE is {settings.TRADING_MODE}, expected OFF"
        )
    if settings.TRADING_ENABLED:
        raise PreflightFailure("TRADING_ENABLED is true, expected false")
    _log("  trading: OFF / disabled")

    # 2 — no signer may exist anywhere.
    from app.services.blockchain import providers

    concrete = [
        cls.__name__ for cls in providers.WalletSigner.__subclasses__()
    ]
    if concrete:
        raise PreflightFailure(f"a WalletSigner implementation exists: {concrete}")
    _log("  signer: none implemented")

    # 3 — credentials must be configured but never logged.
    if not settings.HELIUS_API_KEY:
        raise PreflightFailure("HELIUS_API_KEY is not configured")
    probe = redact_url(f"wss://mainnet.helius-rpc.com/?api-key={settings.HELIUS_API_KEY}")
    if settings.HELIUS_API_KEY[:6] in probe:
        raise PreflightFailure("redaction leaks key material — refusing to connect")
    _log(f"  endpoint: {probe}")

    # 4 — no competing listener. `app/main.py`'s lifespan starts one with
    #     NO experiment target, so it subscribes all seventeen MONITORING
    #     wallets. Worse for evidence: its traces are also REAL_EXTERNAL,
    #     so this runner could report a trace it did not produce while its
    #     own counter stayed at zero.
    import subprocess as _sp

    competing = _sp.run(
        ["pgrep", "-fl", "uvicorn app.main"],
        capture_output=True, text=True,
    ).stdout.strip()
    if competing:
        raise PreflightFailure(
            "another application process is running and will hold its own "
            "Helius subscriptions:\n  " + competing.replace("\n", "\n  ") +
            "\nStop it before running the experiment; two listeners make the "
            "evidence unattributable."
        )
    _log("  competing listeners: none")

    # 5 — exactly one eligible target, resolved from the database.
    if not experiment.experiment_requested():
        raise PreflightFailure(
            "LIVE_EXPERIMENT_WALLETS is not set; refusing to subscribe every "
            "MONITORING wallet"
        )
    configured = experiment.configured_targets()
    if len(configured) != 1:
        raise PreflightFailure(
            f"{len(configured)} targets configured; this run subscribes exactly one"
        )
    if configured[0] != target:
        raise PreflightFailure("configured target does not match --target")

    engine = diagnostic_engine()
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT address, wallet_type, is_active, status FROM tracked_wallets "
                "WHERE status='MONITORING' AND is_active=true"
            ))).fetchall()

        candidates = [
            experiment.WalletCandidate(r[0], r[1], bool(r[2]), str(r[3]))
            for r in rows
        ]
        resolved = experiment.resolve_targets(candidates)      # raises if unsafe
        if len(resolved) != 1:
            raise PreflightFailure(f"resolved {len(resolved)} targets, expected 1")
        _log(f"  target: {resolved[0][:6]}…{resolved[0][-4:]} "
             f"(1 of {len(candidates)} monitoring wallets)")

        # 6 — database baseline, captured before anything connects.
        baseline = await _counts(
            engine, CONTEXT_TABLES + OBSERVATION_TABLES + EXECUTION_TABLES
        )
        _log(f"  baseline captured for {len(baseline)} tables")

        # Existing REAL_EXTERNAL traces, so a trace this run did NOT
        # produce can never be reported as its evidence.
        async with engine.connect() as conn:
            known = {
                r[0] for r in (await conn.execute(text(
                    "SELECT correlation_id FROM pipeline_traces "
                    "WHERE event_source = 'REAL_EXTERNAL'"
                ))).fetchall()
            }
        _log(f"  pre-existing REAL_EXTERNAL traces: {len(known)}")
    finally:
        await engine.dispose()

    _log("preflight PASSED")
    return {"target": resolved[0], "baseline": baseline, "known_traces": known}


async def run(target: str, timeout: int) -> int:
    # One-off runner: NullPool, so this experiment cannot reserve a
    # slice of the pooler's 15-client budget while it waits for an
    # event. See app/core/database.diagnostic_engine.
    from app.core.database import diagnostic_engine

    from app.core.config import settings
    from app.services.runtime.manager import runtime_manager

    checks = await preflight(target)
    baseline = checks["baseline"]

    stop = asyncio.Event()
    reason = {"why": None}

    def _on_signal(name):
        def handler(*_):
            reason["why"] = name
            stop.set()
        return handler

    loop = asyncio.get_event_loop()
    for sig, name in ((signal.SIGINT, "SIGINT"), (signal.SIGTERM, "SIGTERM")):
        try:
            loop.add_signal_handler(sig, _on_signal(name))
        except NotImplementedError:      # pragma: no cover
            signal.signal(sig, _on_signal(name))

    started = datetime.now(timezone.utc)
    exit_code = 1
    listener = None

    try:
        _log("opening Helius connection (this is the first network action)")
        await runtime_manager.startup()
        listener = runtime_manager.listener
        if listener is None:
            raise RuntimeError("listener did not start")

        deadline = loop.time() + timeout
        while not stop.is_set():
            if listener._events_received > 0:
                reason["why"] = "event"
                # Do NOT shut down yet. The pipeline is still running: it
                # fetches, parses, persists raw evidence and only then
                # writes the trace. Stopping the instant the counter moves
                # cancels it mid-flight — observed on the first live run,
                # which left persist_status=RUNNING, no wallet_transaction
                # and outcome_stage stuck at "received". The event was
                # real; the runner truncated its own evidence.
                await _await_pipeline(listener, checks["known_traces"], checks["target"])
                break
            if loop.time() >= deadline:
                reason["why"] = "timeout"
                break
            # Subscribing more than one wallet is a hard failure, not a
            # warning: the whole point of the run is a single subscription.
            if len(listener.subscribed_wallets) > 1:
                reason["why"] = "too-many-subscriptions"
                break
            await asyncio.sleep(0.5)
        else:
            reason["why"] = reason["why"] or "interrupt"

        health = listener.health()
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()

        _log(f"stopping — reason={reason['why']} elapsed={elapsed:.1f}s")
        _log(f"  events_received          {health['events_received']}")
        _log(f"  unattributed             {health.get('unattributed_notifications')}")
        _log(f"  duplicates               {health.get('duplicate_notifications')}")
        _log(f"  subscribed wallets       {health['subscribed_wallet_count']}")
        _log(f"  connected                {health['connected']}  status={health['status']}")

        if health["subscribed_wallet_count"] != 1:
            _log("FAIL: expected exactly one subscription")
            return 2

        if reason["why"] != "event":
            _log(f"no accepted event within the window — this is information, "
                 f"not a system failure")
            exit_code = 3
        else:
            exit_code = await _verify_event(
                settings, checks["known_traces"], listener, checks["target"]
            )
    finally:
        _log("shutting down listener")
        try:
            await runtime_manager.shutdown()
        except Exception as exc:            # never leave a socket open
            _log(f"shutdown error (ignored): {type(exc).__name__}")

        engine = diagnostic_engine()
        try:
            after = await _counts(
                engine, CONTEXT_TABLES + OBSERVATION_TABLES + EXECUTION_TABLES
            )
        finally:
            await engine.dispose()

        _log("database delta:")
        mutated = []
        for table in CONTEXT_TABLES + OBSERVATION_TABLES + EXECUTION_TABLES:
            before, now = baseline[table], after[table]
            mark = "" if before == now else f"  (+{now - before})"
            _log(f"  {table:22s} {before} -> {now}{mark}")
            if table in EXECUTION_TABLES and now != before:
                mutated.append(table)

        if mutated:
            _log(f"FAIL: execution-side tables changed: {mutated}")
            exit_code = 4

    return exit_code


def _seen_by_this_listener(listener, wallet_address: str, signature: str) -> bool:
    """Did this listener process observe this exact (wallet, signature)?

    Delegates to the listener's public API. This function previously
    inlined `signature in listener._seen_signatures`, which broke
    silently when the dedup cache became observation-keyed: a bare
    signature never matches a `(wallet, signature)` tuple, so every trace
    failed attribution and Gate H could not pass.

    Fails closed if the listener cannot answer. A listener that does not
    expose the API is not evidence that the event was seen.
    """
    probe = getattr(listener, "has_seen_observation", None)
    if not callable(probe):
        return False
    return bool(probe(wallet_address, signature))


async def _await_pipeline(listener, known_traces, target, grace: int = 120) -> None:
    """Let the event finish processing before anything is torn down.

    Waits for a NEW REAL_EXTERNAL trace whose signature this listener saw,
    which is exactly the completion signal — the trace is written in the
    pipeline's `finally`, after persistence. Bounded: a pipeline that
    never finishes must not turn a bounded run into an unbounded one.
    """
    import asyncio as _asyncio

    from sqlalchemy import text
    # One-off runner: NullPool, so this experiment cannot reserve a
    # slice of the pooler's 15-client budget while it waits for an
    # event. See app/core/database.diagnostic_engine.
    from app.core.database import diagnostic_engine

    from app.core.config import settings

    _log(f"event received — waiting up to {grace}s for the pipeline to settle")
    loop = _asyncio.get_event_loop()
    deadline = loop.time() + grace
    engine = diagnostic_engine()
    try:
        while loop.time() < deadline:
            async with engine.connect() as conn:
                rows = (await conn.execute(text(
                    "SELECT correlation_id, source_signature, outcome_stage, "
                    "persist_status FROM pipeline_traces "
                    "WHERE event_source = 'REAL_EXTERNAL'"
                ))).fetchall()
            fresh = [r for r in rows if r[0] not in known_traces]
            settled = [
                r for r in fresh
                if _seen_by_this_listener(listener, target, r[1])
                and r[3] in ("COMPLETED", "FAILED", "SKIPPED")
            ]
            if settled:
                _log(f"  pipeline settled: outcome_stage={settled[0][2]} "
                     f"persist={settled[0][3]}")
                return
            await _asyncio.sleep(2)
        _log("  pipeline did not settle within the grace period")
    finally:
        await engine.dispose()


async def _verify_event(settings, known_traces, listener, target) -> int:
    """Report the trace THIS run produced. Provenance must be real.

    Binding matters. Reading "the newest REAL_EXTERNAL trace" would report
    a row produced by another process or an earlier run as this run's
    evidence. A trace counts only if it is new since preflight AND its
    signature was seen by this listener.
    """
    from sqlalchemy import text
    # One-off runner: NullPool, so this experiment cannot reserve a
    # slice of the pooler's 15-client budget while it waits for an
    # event. See app/core/database.diagnostic_engine.
    from app.core.database import diagnostic_engine

    engine = diagnostic_engine()
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text(
                "SELECT correlation_id, source_signature, event_source, "
                "wallet_address, event_received_at, end_to_end_ms "
                "FROM pipeline_traces WHERE event_source = 'REAL_EXTERNAL' "
                "ORDER BY created_at DESC LIMIT 20"
            ))).fetchall()
    finally:
        await engine.dispose()

    fresh = [r for r in rows if r[0] not in known_traces]
    if not fresh:
        _log("FAIL: an event was accepted but no NEW REAL_EXTERNAL trace exists")
        _log("      (a pre-existing trace is not this run's evidence)")
        return 5

    row = next(
        (r for r in fresh if _seen_by_this_listener(listener, target, r[1])),
        None,
    )
    if row is None:
        _log("FAIL: a new REAL_EXTERNAL trace exists but its signature was "
             "not seen by this listener process")
        _log("      the trace cannot be attributed to this run")
        return 8

    correlation_id, signature, source, wallet, received, e2e = row
    _log("accepted event:")
    _log(f"  correlation_id   {correlation_id}")
    _log(f"  source_signature {signature}")
    _log(f"  event_source     {source}")
    _log(f"  wallet           {wallet[:6]}…{wallet[-4:] if wallet else ''}")
    _log(f"  received_at      {received}")
    _log(f"  end_to_end_ms    {e2e}")

    if source != "REAL_EXTERNAL":
        _log("FAIL: provenance is not REAL_EXTERNAL")
        return 6
    if not signature:
        _log("FAIL: no source signature persisted")
        return 7

    _log("NEXT: verify this signature independently on a public Solana RPC —")
    _log("      Helius must not be the sole authority for its own event.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True,
                        help="wallet address; must match LIVE_EXPERIMENT_WALLETS")
    parser.add_argument("--timeout", type=int, default=900,
                        help="hard wall-clock limit in seconds (default 900)")
    args = parser.parse_args()

    if args.timeout <= 0 or args.timeout > 3600:
        _log("timeout must be between 1 and 3600 seconds")
        return 2

    try:
        return asyncio.run(run(args.target, args.timeout))
    except PreflightFailure as exc:
        _log(f"PREFLIGHT FAILED — no connection was opened: {exc}")
        return 1
    except KeyboardInterrupt:
        _log("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
