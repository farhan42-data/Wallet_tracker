"""The listener's dedup cache (BLOCKER 7, and BLOCKER 3 one layer up).

Two defects in the same six lines.

1. Trimming claimed to keep the most recent half:

       self._seen_signatures = set(list(self._seen_signatures)[5000:])

   `_seen_signatures` is a plain `set`. Iteration order is a function of
   hash layout, not insertion, so slicing a list built from it discards
   an arbitrary half. After a trim an old signature could be accepted
   again while a signature from seconds ago was forgotten.

2. The cache is keyed on the signature alone. One chain transaction
   involving two tracked wallets produces two notifications with the same
   signature, so the second wallet's notification was dropped here —
   BEFORE reaching the pipeline, and therefore before the wallet-scoped
   database identity could preserve it. Fixing the database alone would
   not have fixed the data loss.

The in-memory cache remains an optimisation only. The database claim
(`ON CONFLICT` on `(wallet_id, signature)`) stays authoritative: this
cache is process-local, bounded, and does not survive a restart.
"""

from __future__ import annotations

import pytest

from app.services.blockchain.listener import BlockchainListener

WALLET_A = "So11111111111111111111111111111111111111112"
WALLET_B = "So11111111111111111111111111111111111111113"


def _notification(signature: str, subscription_id: int) -> dict:
    return {
        "method": "logsNotification",
        "params": {
            "subscription": subscription_id,
            "result": {
                "context": {"slot": 1},
                "value": {
                    "signature": signature,
                    "logs": ["Program log: instruction: Swap"],
                    "err": None,
                },
            },
        },
    }


async def _listener_with(*wallets):
    seen = []

    async def on_event(event):
        seen.append((event.get("wallet_address"), event.get("signature")))

    listener = BlockchainListener(on_event=on_event)
    for i, wallet in enumerate(wallets):
        listener._subscriptions[wallet] = 100 + i
    return listener, seen


class TestDedupIsWalletScoped:
    async def test_two_wallets_in_one_transaction_both_dispatch(self):
        listener, seen = await _listener_with(WALLET_A, WALLET_B)
        shared = "SHAREDSIG"

        await listener._handle_message(_notification(shared, 100))
        await listener._handle_message(_notification(shared, 101))

        assert seen == [(WALLET_A, shared), (WALLET_B, shared)], (
            f"one transaction involving two tracked wallets dispatched "
            f"{len(seen)} event(s): {seen}. The second wallet was suppressed "
            f"by the dedup cache before the pipeline ever saw it."
        )

    async def test_the_same_wallet_still_deduplicates(self):
        listener, seen = await _listener_with(WALLET_A)
        await listener._handle_message(_notification("SIG", 100))
        await listener._handle_message(_notification("SIG", 100))

        assert len(seen) == 1, f"replay dispatched {len(seen)} events"
        assert listener.health()["duplicate_notifications"] == 1


class TestTrimmingKeepsTheMostRecent:
    """Asserted on cache CONTENTS, not on dispatch behaviour.

    Written first as "replay the newest signature and expect a duplicate",
    which passed against the broken implementation — a set trim keeps an
    arbitrary half, and that half happened to include the probe. A test
    whose result depends on hash layout proves nothing. These assert the
    invariant directly.
    """

    async def test_every_recent_signature_survives_a_trim(self):
        listener, _ = await _listener_with(WALLET_A)
        listener._max_seen = 100

        for i in range(140):
            await listener._handle_message(_notification(f"SIG{i:04d}", 100))

        retained = set(listener._seen_signatures)
        newest = {
            listener._dedup_key(WALLET_A, f"SIG{i:04d}")
            for i in range(140 - len(retained), 140)
        }
        missing = newest - retained
        assert not missing, (
            f"{len(missing)} of the most recent {len(newest)} signatures were "
            f"evicted while older ones were kept — the trim is not "
            f"recency-ordered. Examples: {sorted(missing)[:5]}"
        )

    async def test_the_cache_stays_bounded(self):
        listener, _ = await _listener_with(WALLET_A)
        listener._max_seen = 100

        for i in range(500):
            await listener._handle_message(_notification(f"S{i:04d}", 100))

        size = len(listener._seen_signatures)
        assert size <= listener._max_seen, (
            f"dedup cache grew to {size}, above the {listener._max_seen} bound"
        )

    async def test_the_oldest_entries_are_the_ones_evicted(self):
        listener, seen = await _listener_with(WALLET_A)
        listener._max_seen = 10

        for i in range(30):
            await listener._handle_message(_notification(f"E{i:03d}", 100))

        assert listener._dedup_key(WALLET_A, "E000") not in (
            listener._seen_signatures
        ), "the oldest signature survived 29 newer ones"
        assert listener._dedup_key(WALLET_A, "E029") in (
            listener._seen_signatures
        ), "the newest signature was evicted"
