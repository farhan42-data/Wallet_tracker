"""Real-time detection on Robinhood Chain.

Verified live before these were written: four real trades detected in
28 seconds, each carrying REAL_EXTERNAL provenance. What follows covers
the failure modes that live verification cannot show, because they only
appear when something goes wrong.

The listener's job is deliberately tiny — detect, and hand the fact to
the durable receive boundary. Everything that makes the pipeline safe
already exists and is chain-agnostic, so the risk here is not in what
the listener does but in what it might silently fail to do.
"""

from __future__ import annotations

import pytest

from app.services.blockchain.listener import (
    EVENT_SOURCE_REAL_EXTERNAL, PROVENANCE_KEY, resolve_event_source,
)
from app.services.blockchain.robinhood_listener import (
    POLL_OVERLAP_BLOCKS, ListenerStatus, RobinhoodListener,
)

WALLET = "0xb33b3d28fd7e21ae2734f85b0abbf4da39701a7f"
OTHER = "0xcc4bc7882d5ec4a3716e589ab3d816b61ae47a1a"


class _Accepted:
    duplicate = False


class _Duplicate:
    duplicate = True


def _listener(on_event=None, **kw):
    return RobinhoodListener(on_event=on_event, **kw)


class TestProvenanceIsEarned:
    """REAL_EXTERNAL must be unforgeable, and this listener must earn it.

    The capability is an OBJECT held by code that genuinely observed the
    chain, not a string anyone can write into a dict. A listener that
    only *claimed* REAL_EXTERNAL would be downgraded to UNKNOWN — and
    silently, since nothing raises.
    """

    async def test_emitted_events_resolve_as_real_external(self):
        seen = []

        async def on_event(event):
            seen.append(event)
            return _Accepted()

        lis = _listener(on_event)
        await lis._emit("0xabc", WALLET)

        assert resolve_event_source(seen[0]) == EVENT_SOURCE_REAL_EXTERNAL

    async def test_a_forged_claim_would_not_survive(self):
        """Guards the guard: the string alone must not be enough."""
        forged = {
            "signature": "0xabc",
            "wallet_address": WALLET,
            "event_source": EVENT_SOURCE_REAL_EXTERNAL,
        }
        assert resolve_event_source(forged) != EVENT_SOURCE_REAL_EXTERNAL

    async def test_the_event_shape_matches_the_solana_listener(self):
        """`receive_observation` is chain-agnostic and reads these keys.

        The key stays named `signature` for what EVM calls a transaction
        hash: the durable schema, the idempotency key and every
        downstream consumer already use that name, and renaming it here
        would fork the pipeline for a vocabulary preference.
        """
        seen = []

        async def on_event(event):
            seen.append(event)
            return _Accepted()

        await _listener(on_event)._emit("0xabc", WALLET)
        event = seen[0]

        assert event["signature"] == "0xabc"
        assert event["wallet_address"] == WALLET
        assert PROVENANCE_KEY in event
        assert event["type"] == "wallet_transaction"


class TestAcceptanceAccounting:
    """A detection is only 'received' once the boundary says so."""

    async def test_a_rejected_event_is_not_counted_as_received(self):
        """The Solana listener learned this the hard way.

        Recording a signature locally before the database confirmed it
        meant a swallowed exception consumed the event permanently — it
        was never retried, because the listener believed it was done.
        """
        async def explode(event):
            raise RuntimeError("database unreachable")

        lis = _listener(explode)
        await lis._emit("0xabc", WALLET)

        assert lis.events_received == 0
        assert lis.failed_acceptances == 1

    async def test_a_rejection_does_not_propagate(self):
        """One bad event must not kill the listener."""
        async def explode(event):
            raise RuntimeError("boom")

        await _listener(explode)._emit("0xabc", WALLET)  # must not raise

    async def test_duplicates_are_counted_separately(self):
        async def dupe(event):
            return _Duplicate()

        lis = _listener(dupe)
        await lis._emit("0xabc", WALLET)

        assert lis.events_received == 0
        assert lis.duplicate_notifications == 1

    async def test_nothing_is_emitted_without_a_transaction_id(self):
        seen = []

        async def on_event(event):
            seen.append(event)
            return _Accepted()

        await _listener(on_event)._emit(None, WALLET)
        assert seen == []


def _to(wallet, tx, block=1):
    """A Transfer log delivering a token TO `wallet` — a buy."""
    return {"transactionHash": tx, "blockNumber": hex(block),
            "topics": ["0xtransfer", "0x" + "0" * 64,
                       "0x" + "0" * 24 + wallet[2:]]}


def _from(wallet, tx, block=1):
    """A Transfer log sending a token FROM `wallet` — a sell."""
    return {"transactionHash": tx, "blockNumber": hex(block),
            "topics": ["0xtransfer", "0x" + "0" * 24 + wallet[2:],
                       "0x" + "0" * 64]}


class TestScanning:
    """Where a missed trade would actually come from."""

    async def test_both_topic_positions_are_queried(self, monkeypatch):
        """A wallet is the sender on sells and the recipient on buys.

        Querying one position returns half a wallet's activity, and
        which half depends on whether it is mostly buying or selling —
        so the bug presents as a quiet wallet, not a broken listener.
        """
        queried = []

        async def fake_call(method, params):
            queried.append(params[0]["topics"])
            return []

        lis = _listener()
        await lis.subscribe(WALLET)
        monkeypatch.setattr(lis.logs, "call", fake_call)
        await lis._scan(1, 10)

        topic = lis._topic(WALLET)
        assert any(t[1] and topic in t[1] for t in queried), "sells not queried"
        assert any(t[2] and topic in t[2] for t in queried), "buys not queried"

    async def test_one_query_per_position_covers_every_wallet(
        self, monkeypatch,
    ):
        """Two calls per scan, not two per wallet, via a topic OR-list."""
        queried = []

        async def fake_call(method, params):
            queried.append(params[0]["topics"])
            return []

        lis = _listener()
        for w in (WALLET, OTHER, "0x" + "ab" * 20):
            await lis.subscribe(w)
        monkeypatch.setattr(lis.logs, "call", fake_call)
        await lis._scan(1, 10)

        assert len(queried) == 2
        assert all(
            len([p for p in t[1:] if p]) == 1 and len([p for p in t[1:] if p][0]) == 3
            for t in queried
        )

    async def test_one_transaction_is_emitted_once(self, monkeypatch):
        """A swap emits several Transfer logs and matches both queries.

        Observed live on BOTH transports: twice in one polling scan, and
        three times in four seconds over WebSocket, where every log
        arrives as its own push. The receive boundary is idempotent so
        this was never wrong — it was a wasted database round trip per
        duplicate, on a path whose whole design is to stay cheap enough
        to keep up with a chain.
        """
        emitted = []

        async def on_event(event):
            emitted.append(event["signature"])
            return _Accepted()

        async def fake_call(method, params):
            return [_to(WALLET, "0xsame"), _to(WALLET, "0xsame"),
                    _from(WALLET, "0xother")]

        lis = _listener(on_event)
        await lis.subscribe(WALLET)
        monkeypatch.setattr(lis.logs, "call", fake_call)
        await lis._scan(1, 10)

        assert sorted(emitted) == ["0xother", "0xsame"]

    async def test_a_transfer_between_two_watched_wallets_emits_for_both(
        self, monkeypatch,
    ):
        emitted = []

        async def on_event(event):
            emitted.append(event["wallet_address"])
            return _Accepted()

        log = {"transactionHash": "0xboth", "blockNumber": "0x1", "topics": [
            "0xtransfer", "0x" + "0" * 24 + WALLET[2:],
            "0x" + "0" * 24 + OTHER[2:]]}

        async def fake_call(method, params):
            return [log]

        lis = _listener(on_event)
        await lis.subscribe(WALLET)
        await lis.subscribe(OTHER)
        monkeypatch.setattr(lis.logs, "call", fake_call)
        await lis._scan(1, 10)
        assert sorted(emitted) == sorted([WALLET, OTHER])

    async def test_a_failed_scan_degrades_rather_than_dying(
        self, monkeypatch,
    ):
        from app.services.blockchain.evm_rpc import RpcError

        async def fake_call(method, params):
            raise RpcError("HTTP 429 from the node")

        lis = _listener()
        await lis.subscribe(WALLET)
        monkeypatch.setattr(lis.logs, "call", fake_call)
        assert await lis._scan(1, 10) is False  # must not raise

        assert lis.status is ListenerStatus.DEGRADED
        assert "429" in (lis.last_error or "")

    async def test_the_overlap_margin_exists(self):
        """A skipped block is a missed trade that nothing recovers.

        Re-reading a few blocks costs duplicates, which are free — the
        boundary is idempotent. Skipping one costs a trade, which is
        not.
        """
        assert POLL_OVERLAP_BLOCKS >= 1

    async def test_unwatched_wallets_are_not_scanned(self, monkeypatch):
        queried = []

        async def fake_call(method, params):
            queried.append(params)
            return []

        lis = _listener()
        monkeypatch.setattr(lis.logs, "call", fake_call)
        await lis._scan(1, 10)
        assert queried == []


class TestTheSweepNeverSkipsARange:
    """The high-water mark moves only after a range was actually read."""

    def _chain(self, head, fail=False):
        state = {"head": head, "fail": fail, "ranges": []}

        async def fake_call(method, params):
            from app.services.blockchain.evm_rpc import RpcError

            if method == "eth_blockNumber":
                return hex(state["head"])
            state["ranges"].append((int(params[0]["fromBlock"], 16),
                                    int(params[0]["toBlock"], 16)))
            if state["fail"]:
                raise RpcError("HTTP 429 from the node")
            return []
        return state, fake_call

    async def test_a_failed_sweep_is_read_again(self, monkeypatch):
        """The poll loop used to set `_last_block = latest` after `_scan`
        whether or not the scan succeeded. The comment said the range
        would be re-read; it never was."""
        state, fake_call = self._chain(100)
        lis = _listener()
        await lis.subscribe(WALLET)
        monkeypatch.setattr(lis.logs, "call", fake_call)

        await lis._sweep()                  # establishes the mark at 100
        state["head"], state["fail"] = 150, True
        assert await lis._sweep() is False
        assert lis._last_block == 100, "a failed range was marked as read"

        state["fail"] = False
        state["ranges"].clear()
        state["head"] = 160
        assert await lis._sweep() is True
        assert all(lo <= 100 - POLL_OVERLAP_BLOCKS for lo, _ in state["ranges"])
        assert lis._last_block == 160

    async def test_a_wallet_added_later_is_watched_from_then(
        self, monkeypatch,
    ):
        """Not handed the trades from before it was watched — each would
        arrive looking like a fresh signal to copy."""
        state, fake_call = self._chain(100)
        lis = _listener()
        monkeypatch.setattr(lis.logs, "call", fake_call)

        await lis._sweep()                  # nothing watched
        state["head"] = 5_000
        await lis.subscribe(WALLET)
        await lis._sweep()
        assert state["ranges"] == [], "scanned history for a new wallet"
        assert lis._last_block == 5_000


class TestTheRuntimeManagerInterface:
    """The manager calls `subscribe_wallet`/`unsubscribe_wallet`.

    This class had only `subscribe`/`unsubscribe`, so the first Robinhood
    wallet the reconciler tried to watch raised AttributeError on every
    pass. Unseen because with zero wallets the calling loop never runs.
    """

    def test_every_listener_method_the_manager_calls_exists(self):
        import inspect
        import re

        from app.services.blockchain.listener import BlockchainListener
        from app.services.runtime import manager

        called = set(re.findall(
            r"self\._listener\.([a-z_]+)", inspect.getsource(manager)
        ))
        assert "subscribe_wallet" in called  # the test would be vacuous
        # Instances, not classes: `status` is set in __init__.
        robinhood, solana = _listener(), BlockchainListener(on_event=None)
        for name in called:
            assert hasattr(robinhood, name), (
                f"the manager calls listener.{name}, which the Robinhood "
                f"listener does not have"
            )
            assert hasattr(solana, name), name

    async def test_a_non_evm_address_is_refused(self):
        """A base58 address lowercased into a topic matches nothing,
        forever, while the listener reports healthy."""
        lis = _listener()
        ok = await lis.subscribe_wallet(
            "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
        )
        assert ok is False
        assert lis.subscribed_wallets == []


class _FakeSocket:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        import json

        self.sent.append(json.loads(raw))


class TestLiveResubscription:
    """A wallet added while connected must reach the open socket."""

    async def test_make_before_break(self):
        import json

        lis = _listener(ws_url="wss://x/y")
        ws = _FakeSocket()
        await lis.subscribe_wallet(WALLET)
        await lis._resubscribe(ws)
        for req in list(ws.sent):
            await lis._handle_frame(ws, json.dumps(
                {"id": req["id"], "result": f"sub-{req['id']}"}))
        assert len(lis._sub_ids) == 2

        ws.sent.clear()
        await lis.subscribe_wallet(OTHER)
        await lis._resubscribe(ws)

        methods = [m["method"] for m in ws.sent]
        assert methods == ["eth_subscribe", "eth_subscribe",
                           "eth_unsubscribe", "eth_unsubscribe"], (
            "old subscriptions were dropped before new ones were requested"
        )
        topics = ws.sent[0]["params"][1]["topics"]
        assert lis._topic(OTHER) in (topics[1] or topics[2])

    async def test_nothing_watched_subscribes_to_nothing(self):
        """An empty topic list is a WILDCARD — every Transfer on chain."""
        lis = _listener(ws_url="wss://x/y")
        ws = _FakeSocket()
        await lis._resubscribe(ws)
        assert [m for m in ws.sent if m["method"] == "eth_subscribe"] == []

    async def test_a_stale_confirmation_is_cancelled_not_leaked(self):
        import json

        lis = _listener(ws_url="wss://x/y")
        ws = _FakeSocket()
        await lis.subscribe_wallet(WALLET)
        await lis._resubscribe(ws)
        first = [m["id"] for m in ws.sent]
        await lis.subscribe_wallet(OTHER)
        await lis._resubscribe(ws)      # before the first were confirmed

        ws.sent.clear()
        await lis._handle_frame(ws, json.dumps({"id": first[0], "result": "old"}))
        assert "old" not in lis._sub_ids
        assert ws.sent[0]["method"] == "eth_unsubscribe"
        assert ws.sent[0]["params"] == ["old"]

    async def test_a_refused_subscription_is_an_error_not_silence(self):
        import json

        from app.services.blockchain.evm_rpc import RpcError

        lis = _listener(ws_url="wss://x/y")
        ws = _FakeSocket()
        await lis.subscribe_wallet(WALLET)
        await lis._resubscribe(ws)
        with pytest.raises(RpcError):
            await lis._handle_frame(ws, json.dumps(
                {"id": ws.sent[0]["id"], "error": {"message": "too many topics"}}))

    async def test_end_to_end_over_a_real_socket(self, monkeypatch):
        """The concurrency is the risky part, so it runs for real: a
        local WebSocket server, a wallet added AFTER connecting, and an
        event pushed only to the subscription that wallet produced."""
        import asyncio
        import json

        import websockets

        received, emitted = [], []
        pushed = asyncio.Event()

        async def server(ws, path=None):
            async for raw in ws:
                msg = json.loads(raw)
                received.append(msg)
                if msg["method"] == "eth_subscribe":
                    await ws.send(json.dumps(
                        {"jsonrpc": "2.0", "id": msg["id"],
                         "result": f"s{msg['id']}"}))
                    topics = msg["params"][1]["topics"]
                    watched = topics[2] or []
                    if "0x" + "0" * 24 + OTHER[2:] in watched:
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "method": "eth_subscription",
                            "params": {"subscription": f"s{msg['id']}",
                                       "result": _to(OTHER, "0xlate")}}))
                        pushed.set()

        async def on_event(event):
            emitted.append((event["wallet_address"], event["signature"]))
            return _Accepted()

        async def no_chain(method, params):
            return hex(1) if method == "eth_blockNumber" else []

        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            lis = _listener(on_event, ws_url=f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(lis.logs, "call", no_chain)
            await lis.subscribe_wallet(WALLET)
            task = asyncio.ensure_future(lis.start())
            for _ in range(100):
                if lis._sub_ids:
                    break
                await asyncio.sleep(0.02)

            await lis.subscribe_wallet(OTHER)          # after connecting
            await asyncio.wait_for(pushed.wait(), 3)
            for _ in range(100):
                if emitted:
                    break
                await asyncio.sleep(0.02)

            lis._running = False
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        assert (OTHER, "0xlate") in emitted
        assert lis.subscription_updates >= 2


class TestSubscriptions:
    async def test_subscribe_is_idempotent_and_case_folded(self):
        lis = _listener()
        await lis.subscribe(WALLET.upper().replace("0X", "0x"))
        await lis.subscribe(WALLET)
        assert lis.subscribed_wallets == [WALLET.lower()]

    async def test_unsubscribe_removes(self):
        lis = _listener()
        await lis.subscribe(WALLET)
        await lis.unsubscribe(WALLET)
        assert lis.subscribed_wallets == []

    def test_transport_reflects_configuration(self):
        assert _listener().transport == "POLLING"
        assert _listener(ws_url="wss://x/y").transport == "WEBSOCKET"


class TestWalletAttribution:
    """A delivered log does not say which subscription matched it."""

    def test_the_wallet_is_recovered_from_indexed_topics(self):
        lis = _listener()
        import asyncio

        asyncio.get_event_loop_policy()
        lis._watched.add(WALLET)

        log = {"topics": [
            "0xtransfer",
            "0x" + "0" * 24 + WALLET[2:],
            "0x" + "0" * 24 + OTHER[2:],
        ]}
        assert lis._wallet_for(log) == WALLET

    def test_an_unrelated_log_attributes_to_nothing(self):
        lis = _listener()
        lis._watched.add(WALLET)
        log = {"topics": ["0xtransfer",
                          "0x" + "0" * 24 + OTHER[2:],
                          "0x" + "0" * 24 + OTHER[2:]]}
        assert lis._wallet_for(log) is None


class TestHealthIsMeasuredNotAsserted:
    def test_health_reports_counters(self):
        h = _listener().health()
        for key in (
            "status", "chain", "transport", "subscribed_wallet_count",
            "events_received", "failed_acceptances", "last_block_scanned",
        ):
            assert key in h
        assert h["chain"] == "ROBINHOOD"


class TestTheDuplicateCache:
    """Shared by both transports, and recorded only after acceptance."""

    async def test_a_repeat_is_suppressed_across_transports(self):
        """The WebSocket path had no dedupe at all until it was measured.

        The polling scan deduplicated within a pass, which said nothing
        about pushes — and pushes are per-log, so a single swap arrived
        three times.
        """
        emitted = []

        async def on_event(event):
            emitted.append(event["signature"])
            return _Accepted()

        lis = _listener(on_event)
        await lis._emit("0xsame", WALLET)
        await lis._emit("0xsame", WALLET)
        await lis._emit("0xsame", WALLET)

        assert emitted == ["0xsame"]
        assert lis.duplicate_notifications == 2

    async def test_the_same_transaction_for_a_DIFFERENT_wallet_still_emits(
        self,
    ):
        """Two watched wallets can both be parties to one transaction.

        Keying the cache on the transaction alone would silently drop
        the second wallet's copy of a trade they genuinely made — which
        is exactly the bug the Solana path had when it deduplicated
        before attributing.
        """
        emitted = []

        async def on_event(event):
            emitted.append((event["wallet_address"], event["signature"]))
            return _Accepted()

        lis = _listener(on_event)
        await lis._emit("0xshared", WALLET)
        await lis._emit("0xshared", OTHER)

        assert len(emitted) == 2

    async def test_a_REJECTED_event_is_not_remembered(self):
        """The ordering that the Solana listener got wrong.

        Recording locally before the database confirmed meant a
        swallowed exception consumed the event permanently: the listener
        believed it was done and never saw it again. A failed acceptance
        must leave no trace, so the next delivery retries.
        """
        attempts = []

        async def flaky(event):
            attempts.append(event["signature"])
            if len(attempts) == 1:
                raise RuntimeError("database unreachable")
            return _Accepted()

        lis = _listener(flaky)
        await lis._emit("0xabc", WALLET)   # fails
        await lis._emit("0xabc", WALLET)   # must be retried, not suppressed

        assert attempts == ["0xabc", "0xabc"]
        assert lis.events_received == 1
        assert lis.failed_acceptances == 1

    async def test_a_duplicate_reported_by_the_boundary_is_not_cached(self):
        """The boundary already had it; we did not accept anything new."""
        async def dupe(event):
            return _Duplicate()

        lis = _listener(dupe)
        await lis._emit("0xabc", WALLET)
        assert lis._recent == {}

    async def test_the_cache_is_bounded(self):
        """An unbounded set in a process watching a busy chain leaks.

        Eviction is harmless: the boundary is idempotent, so a forgotten
        entry costs one wasted insert attempt, never a double trade.
        """
        from app.services.blockchain.robinhood_listener import (
            RECENT_CACHE_SIZE,
        )

        async def on_event(event):
            return _Accepted()

        lis = _listener(on_event)
        for i in range(RECENT_CACHE_SIZE + 50):
            await lis._emit(f"0x{i}", WALLET)

        assert len(lis._recent) <= RECENT_CACHE_SIZE

    async def test_eviction_is_oldest_first(self):
        from app.services.blockchain.robinhood_listener import (
            RECENT_CACHE_SIZE,
        )

        async def on_event(event):
            return _Accepted()

        lis = _listener(on_event)
        await lis._emit("0xfirst", WALLET)
        for i in range(RECENT_CACHE_SIZE + 5):
            await lis._emit(f"0x{i}", WALLET)

        assert f"{WALLET}:0xfirst" not in lis._recent
