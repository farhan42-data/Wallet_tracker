"""The byte-math under the Uniswap exit quoter — PHASE 5.

`uniswap.py` reaches the chain for quotes and pool discovery, and those
paths need a node. But underneath the network calls sits pure, offline
arithmetic — 4-byte selectors, 32-byte topic padding, word extraction,
24-bit two's-complement, a PoolId that is the keccak of an ABI-encoded
key, and the decoding of an `Initialize` log back into that key. That
math was the module's whole risk and had no direct test: it was only
exercised through the marker, where a wrong byte offset does not raise —
it builds a PoolKey that hashes to a pool that does not exist, every
quote against it reverts, and the revert reads as "no liquidity" rather
than as a bug. The decoder guards itself against exactly that by
re-hashing the key and comparing to the PoolId the log carried; these
tests pin both the arithmetic and that guard.

Known-answer anchors are external where one exists (the ERC-20
`transfer` selector; the two's-complement boundaries), and a
round-trip everywhere else: build a key, encode the log an on-chain
`Initialize` would emit, and assert the decoder returns the same key.
No network, no fixtures, no database.
"""

from __future__ import annotations

from app.services.execution.uniswap import (
    INITIALIZE_TOPIC,
    NATIVE,
    ExitQuote,
    PoolKey,
    UniswapQuoter,
    _selector,
    _signed24,
    _topic,
    _word,
)
from app.services.blockchain.evm_rpc import WEI_PER_ETH

TOKEN = "0x" + "ab" * 20
HOOKS = "0x" + "cd" * 20


def _word_hex(value: int) -> str:
    """A single ABI word, negatives sign-extended to 256 bits as the chain does."""
    return f"{value & ((1 << 256) - 1):064x}"


def _initialize_log(key: PoolKey, *, pool_id: str | None = None) -> dict:
    """The log an on-chain `Initialize` emits for `key`.

    Indexed: PoolId, currency0, currency1 (topics 1-3). Data words:
    fee, tickSpacing, hooks, then sqrtPriceX96 and tick, which the
    decoder ignores but a real log always carries.
    """
    data = "0x" + "".join((
        _word_hex(key.fee),
        _word_hex(key.tick_spacing),
        _word_hex(int(key.hooks, 16)),
        _word_hex(0),
        _word_hex(0),
    ))
    return {
        "topics": [
            INITIALIZE_TOPIC,
            pool_id if pool_id is not None else key.pool_id,
            _topic(key.currency0),
            _topic(key.currency1),
        ],
        "data": data,
    }


# ── Selectors ───────────────────────────────────────────────────────────

def test_selector_matches_the_known_erc20_transfer_value():
    # The canonical, externally-known 4-byte selector — not a value this
    # module produced, so it validates the keccak-and-slice, not itself.
    assert _selector("transfer(address,uint256)") == "0xa9059cbb"


def test_selector_is_ten_hex_characters():
    assert len(_selector("quoteExactInputSingle((address,address,uint256,uint24,uint160))")) == 10


# ── 24-bit two's complement ─────────────────────────────────────────────

def test_signed24_reads_the_tick_spacing_sign_bit():
    assert _signed24(60) == 60          # a common positive tickSpacing
    assert _signed24(0) == 0
    assert _signed24(0xFFFFFF) == -1     # all ones
    assert _signed24(0x800000) == -8_388_608  # most negative int24
    assert _signed24(0x7FFFFF) == 8_388_607   # most positive int24


def test_signed24_masks_a_sign_extended_word():
    # int24 -1 arrives ABI-encoded as a full sign-extended 256-bit word.
    assert _signed24((1 << 256) - 1) == -1


# ── Topic padding and word extraction ───────────────────────────────────

def test_topic_left_pads_an_address_to_one_word():
    t = _topic(TOKEN)
    assert t == "0x" + "0" * 24 + "ab" * 20
    assert len(t) == 66  # 0x + 32 bytes


def test_word_extracts_the_nth_abi_word():
    data = "0x" + _word_hex(7) + _word_hex(255)
    assert _word(data, 0) == 7
    assert _word(data, 1) == 255


# ── PoolKey identity ────────────────────────────────────────────────────

def test_pool_id_is_deterministic_and_field_sensitive():
    key = PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE)
    assert key.pool_id == PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE).pool_id
    # Any field change moves the id — it is the hash of the whole key.
    assert key.pool_id != PoolKey(NATIVE, TOKEN, 500, 60, NATIVE).pool_id
    assert key.pool_id != PoolKey(NATIVE, TOKEN, 3000, 10, NATIVE).pool_id
    assert key.pool_id.startswith("0x") and len(key.pool_id) == 66


def test_has_hooks_distinguishes_the_zero_address():
    assert PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE).has_hooks is False
    assert PoolKey(NATIVE, TOKEN, 3000, 60, HOOKS).has_hooks is True


def test_describe_names_hooks_only_when_present():
    assert "hooks" not in PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE).describe()
    assert "hooks" in PoolKey(NATIVE, TOKEN, 3000, 60, HOOKS).describe()


# ── ExitQuote conversion ────────────────────────────────────────────────

def test_expected_out_eth_divides_wei():
    quote = ExitQuote(
        token=TOKEN, amount_in_raw=1, expected_out_raw=WEI_PER_ETH // 2,
        venue="UNISWAP_V4", route="", pools_quoted=1, pools_found=1,
    )
    assert quote.expected_out_eth == 0.5


# ── Initialize-log decoding (the self-checking part) ────────────────────

def test_key_from_initialize_round_trips_an_eth_pool():
    key = PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE)
    assert UniswapQuoter._key_from_initialize(_initialize_log(key)) == key


def test_key_from_initialize_recovers_a_negative_tick_spacing():
    key = PoolKey(NATIVE, TOKEN, 500, -200, NATIVE)
    decoded = UniswapQuoter._key_from_initialize(_initialize_log(key))
    assert decoded == key
    assert decoded.tick_spacing == -200


def test_key_from_initialize_recovers_a_hooked_pool():
    key = PoolKey(NATIVE, TOKEN, 3000, 60, HOOKS)
    decoded = UniswapQuoter._key_from_initialize(_initialize_log(key))
    assert decoded == key
    assert decoded.has_hooks is True


def test_key_from_initialize_rejects_a_key_that_does_not_hash_to_its_id():
    # A decode error that changed one field would look exactly like this:
    # the log's PoolId no longer matches the key. The decoder must drop it,
    # not hand back a pool that does not exist.
    key = PoolKey(NATIVE, TOKEN, 3000, 60, NATIVE)
    tampered = _initialize_log(key, pool_id="0x" + "11" * 32)
    assert UniswapQuoter._key_from_initialize(tampered) is None


def test_key_from_initialize_rejects_a_truncated_log():
    assert UniswapQuoter._key_from_initialize({"topics": [INITIALIZE_TOPIC], "data": "0x"}) is None
    # Enough topics, but the data is short of the three words it must hold.
    short = {
        "topics": [INITIALIZE_TOPIC, "0x" + "00" * 32, _topic(NATIVE), _topic(TOKEN)],
        "data": "0x" + _word_hex(3000),
    }
    assert UniswapQuoter._key_from_initialize(short) is None
