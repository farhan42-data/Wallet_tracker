"""Trade scope — is this token one this product copies?

The product is Solana meme-coin copy-trading. `classify_parsed` calls
anything with SOL on one side and an SPL token on the other a BUY, so a
source wallet rotating into USDC, staking through an LST, or buying
wrapped BTC produced a copy signal indistinguishable from a meme-coin
entry. Those are treasury and hedging moves, not the alpha this system
exists to mirror, and copying them spends a ~1 SOL book on positions it
was never meant to hold.

WHAT THIS IS, HONESTLY
----------------------
This is a DENY LIST, and the distinction matters.

There is no reliable structural test for "is this a meme coin". Anyone
can mint an SPL token; nothing on-chain marks intent. What CAN be
established is the opposite: a short, stable set of well-known
non-meme assets — the major stablecoins, the liquid-staking tokens, the
wrapped majors — whose mint addresses are fixed and verifiable.

So this module answers "is this definitely NOT a meme coin", and treats
everything else as in scope. That is a weaker claim than the name
"meme-coin filter" would suggest, and it is deliberately the weaker
claim, because the alternative — a heuristic that guesses at meme-ness
from supply, name or age — would silently reject real trades and be
impossible to audit. A wrong deny-list entry is one obviously wrong
line; a wrong heuristic is a mystery.

Consequence, stated rather than hidden: a new stablecoin or LST this
list does not know about will be treated as in scope. The failure mode
is over-inclusion, which the sizing and risk stages still bound, rather
than silently dropping trades the user expected to be copied.

`OUT_OF_SCOPE_REASON` values are persisted in skip reasons, so they are
stable strings.
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

# ── Wrapped SOL. Handled by classification, listed for completeness ──
SOL_MINT = "So11111111111111111111111111111111111111112"

# ── Stablecoins ─────────────────────────────────────────────────────
STABLECOINS: Dict[str, str] = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo": "PYUSD",
    "USDSwr9ApdHk5bvJKMjzff41FfuX8bSxdKcR81vTwcA": "USDS",
    "USDH1SM1ojwWUga67PGrgFWUHibbjqMvuMaDkRJTgkX": "USDH",
    "UXPhBoR3qG4UCiGNJfV7MqhHyFqKN68g45GoYvAeL2M": "UXD",
}

# ── Liquid-staking tokens. Staked SOL, not a trade. ─────────────────
LIQUID_STAKING: Dict[str, str] = {
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So": "mSOL",
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn": "jitoSOL",
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1": "bSOL",
    "5oVNBeEEQvYi1cX3ir8Dx5n1P7pdxydbGF2X4TxVusJm": "INF",
    "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v": "jupSOL",
    "LAinEtNLgpmCP9Rvsf5Hn8W6EhNiKLZQti1xfWMLy6X": "laineSOL",
}

# ── Wrapped majors ──────────────────────────────────────────────────
WRAPPED_MAJORS: Dict[str, str] = {
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh": "wBTC",
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs": "wETH",
    "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij": "cbBTC",
}

#: Everything the product will not copy, mint -> symbol.
OUT_OF_SCOPE: Dict[str, str] = {
    **STABLECOINS,
    **LIQUID_STAKING,
    **WRAPPED_MAJORS,
}

# ── Stable reason codes. Persisted in skip reasons. ─────────────────
REASON_STABLECOIN = "OUT_OF_SCOPE_STABLECOIN"
REASON_LIQUID_STAKING = "OUT_OF_SCOPE_LIQUID_STAKING"
REASON_WRAPPED_MAJOR = "OUT_OF_SCOPE_WRAPPED_MAJOR"
REASON_NOT_A_TOKEN = "OUT_OF_SCOPE_NO_TOKEN"

_REASON_BY_GROUP = (
    (STABLECOINS, REASON_STABLECOIN, "a stablecoin"),
    (LIQUID_STAKING, REASON_LIQUID_STAKING, "a liquid-staking token"),
    (WRAPPED_MAJORS, REASON_WRAPPED_MAJOR, "a wrapped major asset"),
)


def in_scope(token_address: Optional[str]) -> Tuple[bool, Optional[str], Optional[str]]:
    """May this product copy a trade in this token?

    Returns `(allowed, reason_code, human_detail)`. `reason_code` is None
    when allowed.

    Note the asymmetry, which is the whole design: a True return means
    "not known to be out of scope", NOT "confirmed meme coin". Callers
    must not treat it as a positive identification.
    """
    if not token_address:
        return (
            False,
            REASON_NOT_A_TOKEN,
            "No token address on the swap, so scope cannot be established.",
        )

    for group, code, description in _REASON_BY_GROUP:
        symbol = group.get(token_address)
        if symbol is not None:
            return (
                False,
                code,
                f"{symbol} is {description}, not a meme coin. This product "
                f"copies Solana meme-coin trades; treasury, staking and "
                f"hedging moves are observed but not mirrored.",
            )

    if token_address == SOL_MINT:
        return (
            False,
            REASON_NOT_A_TOKEN,
            "SOL is the quote asset, not a copyable position.",
        )

    return (True, None, None)


def describe(token_address: Optional[str]) -> str:
    """Symbol for a known out-of-scope mint, else a short address form.

    For logs and skip reasons. Never claims to know the symbol of a token
    that is not on the list — an unknown mint is shown as an address,
    because inventing a name is exactly the kind of quiet fabrication
    this codebase refuses elsewhere.
    """
    if not token_address:
        return "<no token>"
    known = OUT_OF_SCOPE.get(token_address)
    if known:
        return known
    return f"{token_address[:8]}…"
