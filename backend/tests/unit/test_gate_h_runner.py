"""The bounded Gate H runner must be impossible to leave running.

`uvicorn app.main:app` starts an indefinite listener subscribing every
MONITORING wallet — seventeen today, fourteen fixtures. The runner exists
so first contact with a live provider is one wallet, one subscription,
and self-terminating.

These tests do not connect. They drive preflight in a subprocess and
assert it refuses BEFORE any socket is opened, and they check the stop
conditions structurally, because "it stopped in my manual test" is not
evidence that no unbounded path exists.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

RUNNER = os.path.abspath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "..", "scripts", "gate_h_run.py",
))
BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

VALID_ADDRESS = "9" + "A" * 43          # right shape, not a real wallet


#: Environment the runner subprocess is GIVEN, never the one it finds.
#:
#: These tests spawn `scripts/gate_h_run.py`, which is a separate process
#: and therefore not covered by the `"pytest" not in sys.modules` guard in
#: `core/config.py`. It loads the developer's real `.env`, so anything set
#: there leaks into the assertion — a developer with TRADING_ENABLED=true
#: saw every preflight test fail on the FIRST gate ("TRADING_ENABLED is
#: true, expected false") instead of the gate under test.
#:
#: `load_dotenv(override=False)` means a real environment variable always
#: beats the file, so setting these explicitly is enough to pin them.
#: Each test still overrides what it is actually about via `env_extra`.
_PINNED_SUBPROCESS_ENV = {
    "TRADING_ENABLED": "false",
    "TRADING_MODE": "OFF",
}


def _run(args, env_extra=None, timeout=120):
    env = dict(os.environ)
    env.pop("LIVE_EXPERIMENT_WALLETS", None)
    env.update(_PINNED_SUBPROCESS_ENV)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, RUNNER, *args],
        capture_output=True, text=True, timeout=timeout, cwd=BACKEND, env=env,
    )


def _competing_app_is_running() -> bool:
    """Is a real `uvicorn app.main` holding the API port?

    The runner's preflight checks for a competing process BEFORE it
    checks the experiment configuration, so when one is running every
    test below gets the competing-process refusal instead of the gate it
    is asserting on. That is the runner behaving correctly; the tests
    simply cannot observe a later gate while an earlier one fires.
    """
    import socket

    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", 8000)) == 0


#: A SKIP, not a failure.
#:
#: These three were a standing asterisk on every regression: "3 known
#: failures that occur iff a uvicorn process is running concurrently",
#: recorded in MASTER_STATE and re-explained to every reader of a red
#: run. A test that fails for a reason unrelated to the code teaches
#: people to skim failures, which is far more expensive than the
#: coverage it provides. Stated as a skip, the signal is honest: the
#: assertion was not evaluated, and the run is still green when the code
#: is good.
_needs_quiet_port = pytest.mark.skipif(
    _competing_app_is_running(),
    reason=(
        "A uvicorn app.main process is on :8000. The runner refuses on "
        "the competing-process gate before reaching the gate under "
        "test, so this assertion cannot be evaluated. Stop the API "
        "process to run it."
    ),
)


class TestPreflightRefusesBeforeConnecting:
    """Every refusal must happen with no socket opened."""

    @_needs_quiet_port
    def test_no_experiment_configured_refuses(self):
        result = _run(["--target", VALID_ADDRESS, "--timeout", "5"])
        assert result.returncode != 0
        assert "PREFLIGHT FAILED" in result.stdout
        assert "LIVE_EXPERIMENT_WALLETS is not set" in result.stdout
        assert "opening Helius connection" not in result.stdout

    @_needs_quiet_port
    def test_target_mismatch_refuses(self):
        result = _run(["--target", VALID_ADDRESS, "--timeout", "5"],
                      {"LIVE_EXPERIMENT_WALLETS": "B" * 44})
        assert result.returncode != 0
        assert "does not match" in result.stdout
        assert "opening Helius connection" not in result.stdout

    @_needs_quiet_port
    def test_two_targets_refuse(self):
        result = _run(["--target", "AAA", "--timeout", "5"],
                      {"LIVE_EXPERIMENT_WALLETS": "AAA,BBB"})
        assert result.returncode != 0
        assert "exactly one" in result.stdout
        assert "opening Helius connection" not in result.stdout

    def test_an_untracked_target_refuses(self):
        """Resolution consults the database; an unknown wallet fails."""
        result = _run(["--target", VALID_ADDRESS, "--timeout", "5"],
                      {"LIVE_EXPERIMENT_WALLETS": VALID_ADDRESS})
        assert result.returncode != 0
        assert "opening Helius connection" not in result.stdout

    def test_the_endpoint_line_never_shows_key_material(self):
        """Preflight prints the endpoint; it must be redacted."""
        from app.core.config import settings

        result = _run(["--target", VALID_ADDRESS, "--timeout", "5"])
        combined = result.stdout + result.stderr
        key = settings.HELIUS_API_KEY or ""
        if key:
            for length in range(6, len(key) + 1):
                assert key[:length] not in combined, (
                    "the runner printed key material"
                )

    @pytest.mark.parametrize("bad", ["0", "-1", "3601", "99999"])
    def test_an_unreasonable_timeout_is_refused(self, bad):
        result = _run(["--target", VALID_ADDRESS, "--timeout", bad])
        assert result.returncode != 0
        assert "opening Helius connection" not in result.stdout

    def test_a_missing_target_argument_refuses(self):
        result = _run(["--timeout", "5"])
        assert result.returncode != 0


class TestTheRunnerCannotBecomeIndefinite:
    """Structural: the stop conditions must not be optional."""

    @staticmethod
    def _source():
        with open(RUNNER) as handle:
            return handle.read()

    def test_every_stop_condition_is_present(self):
        source = self._source()
        for condition in ('reason["why"] = "event"', 'reason["why"] = "timeout"',
                          "SIGINT", "SIGTERM"):
            assert condition in source, f"missing stop condition: {condition}"

    def test_the_loop_is_deadline_bounded(self):
        source = self._source()
        assert "deadline = loop.time() + timeout" in source
        assert "loop.time() >= deadline" in source

    def test_shutdown_is_in_a_finally(self):
        source = self._source()
        finally_index = source.index("    finally:")
        assert source.index("runtime_manager.shutdown()") > finally_index, (
            "shutdown is not guaranteed on the failure path"
        )

    def test_there_is_no_flag_to_disable_the_timeout(self):
        source = self._source()
        for escape in ("--no-timeout", "--forever", "--indefinite", "--daemon"):
            assert escape not in source

    def test_it_stops_at_the_first_event_not_after_several(self):
        source = self._source()
        assert "_events_received > 0" in source

    def test_more_than_one_subscription_is_a_hard_failure(self):
        source = self._source()
        assert "len(listener.subscribed_wallets) > 1" in source
        assert 'subscribed_wallet_count"] != 1' in source


class TestTheRunnerEnforcesTheSafetyContract:
    @staticmethod
    def _source():
        with open(RUNNER) as handle:
            return handle.read()

    def test_execution_tables_are_all_watched(self):
        source = self._source()
        for table in ("signals", "decisions", "risk_events",
                      "trade_intents", "paper_orders", "paper_positions"):
            assert table in source, f"{table} is not in the mutation contract"

    def test_execution_mutation_is_a_failure_exit(self):
        source = self._source()
        assert "execution-side tables changed" in source
        assert "exit_code = 4" in source

    def test_it_checks_trading_is_off_before_connecting(self):
        source = self._source()
        connect = source.index("opening Helius connection")
        assert source.index("TRADING_MODE is") < connect
        assert source.index("TRADING_ENABLED is true") < connect

    def test_it_checks_no_signer_exists_before_connecting(self):
        source = self._source()
        assert source.index("WalletSigner.__subclasses__") < source.index(
            "opening Helius connection")

    def test_it_refuses_non_real_external_provenance(self):
        source = self._source()
        assert "provenance is not REAL_EXTERNAL" in source

    def test_it_does_not_hardcode_a_wallet_address(self):
        """The target comes from configuration at runtime."""
        import re

        source = self._source()
        for line in source.splitlines():
            if line.strip().startswith("#"):
                continue
            for token in re.findall(r"['\"]([1-9A-HJ-NP-Za-km-z]{32,44})['\"]", line):
                pytest.fail(f"a wallet-shaped literal appears in the runner: {token[:8]}…")

    def test_it_tells_the_operator_to_verify_independently(self):
        source = self._source()
        assert "verify this signature independently" in source


class TestEvidenceIsBoundToThisRun:
    """A trace this run did not produce must never be reported as its own.

    `_verify_event` originally read "the newest REAL_EXTERNAL trace". That
    would have reported a row written by another process, or by an earlier
    run, as this experiment's evidence — and criterion 10 (the trace
    carries the same correlation id) was never actually enforced, only
    assumed.

    Binding is now twofold: the trace must be NEW since preflight, and its
    signature must have been seen by THIS listener process.
    """

    @staticmethod
    def _source():
        with open(RUNNER) as handle:
            return handle.read()

    def test_preflight_records_pre_existing_traces(self):
        source = self._source()
        assert "pre-existing REAL_EXTERNAL traces" in source
        assert "known_traces" in source

    def test_a_pre_existing_trace_is_not_accepted_as_evidence(self):
        source = self._source()
        assert "r[0] not in known_traces" in source
        assert "a pre-existing trace is not this run's evidence" in source

    def test_the_signature_must_have_been_seen_by_this_listener(self):
        """Structural only — the BEHAVIOUR is in test_gate_h_attribution.py.

        This assertion used to read `"_seen_signatures" in source`, and it
        stayed green while the cache became observation-keyed and the
        runner's membership test became permanently False (P0-1). A source
        string cannot notice that the meaning under it inverted, so the
        real coverage moved to behavioural tests and what remains here is
        only "the wiring is in this function".
        """
        source = self._source()
        assert "_seen_by_this_listener" in source
        assert "not seen by this listener process" in source

    def test_it_no_longer_takes_simply_the_newest_trace(self):
        """Pins the cause: LIMIT 1 with no binding was the defect."""
        source = self._source()
        assert "ORDER BY created_at DESC LIMIT 1" not in source


class TestCompetingListenerIsRefused:
    """Two listeners make the evidence unattributable.

    `app/main.py`'s lifespan starts a listener with no experiment target,
    subscribing all seventeen MONITORING wallets. Its traces are also
    REAL_EXTERNAL, so a concurrent application process could produce the
    trace while this runner's own counter stayed at zero.
    """

    @staticmethod
    def _source():
        with open(RUNNER) as handle:
            return handle.read()

    def test_preflight_checks_for_a_competing_process(self):
        source = self._source()
        assert "uvicorn app.main" in source
        assert "two listeners make the" in source

    def test_the_check_precedes_the_connection(self):
        source = self._source()
        assert source.index("competing listeners") < source.index(
            "opening Helius connection")

    def test_a_running_application_blocks_the_experiment(self):
        """Behavioural: start a process matching the pattern and confirm
        preflight refuses before any socket is opened."""
        import subprocess
        import time

        fake = subprocess.Popen(
            ["bash", "-c", "exec -a 'uvicorn app.main:app --port 9998' sleep 20"],
        )
        try:
            time.sleep(1)
            result = _run(["--target", VALID_ADDRESS, "--timeout", "5"])
            assert result.returncode != 0
            assert "another application process is running" in result.stdout
            assert "opening Helius connection" not in result.stdout
        finally:
            fake.terminate()
            fake.wait(timeout=10)


class TestTheRunnerWaitsForThePipeline:
    """Stopping when the counter moves truncates the evidence.

    Observed on the first live run: a genuine event arrived in 27s, but
    the runner shut down the instant `events_received` incremented and
    cancelled the pipeline mid-persist. The trace was written with
    persist_status=RUNNING, outcome_stage="received", and no
    wallet_transaction row. The event was real; the runner destroyed its
    own evidence — and then reported FAIL because it had also queried for
    the trace before the pipeline wrote it.
    """

    @staticmethod
    def _source():
        with open(RUNNER) as handle:
            return handle.read()

    def test_it_waits_for_the_pipeline_before_breaking(self):
        source = self._source()
        assert "_await_pipeline(listener" in source
        assert source.index("_await_pipeline(listener") < source.index(
            'reason["why"] = "timeout"')

    def test_the_wait_is_bounded(self):
        """A stalled pipeline must not make a bounded run unbounded."""
        source = self._source()
        assert "grace: int = 120" in source
        assert "did not settle within the grace period" in source

    def test_settlement_requires_a_finished_persist_stage(self):
        source = self._source()
        assert '"COMPLETED", "FAILED", "SKIPPED"' in source

    def test_settlement_requires_this_listener_to_have_seen_it(self):
        source = self._source()
        wait = source.index("async def _await_pipeline")
        verify = source.index("async def _verify_event")
        body = source[wait:verify]
        assert "_seen_by_this_listener" in body
        assert "known_traces" in body

    def test_shutdown_still_happens_after_the_wait(self):
        source = self._source()
        assert source.index("_await_pipeline(listener") < source.index(
            "runtime_manager.shutdown()")
