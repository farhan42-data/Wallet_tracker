"""Token symbols and names, resolved once and cached.

THE PROBLEM THIS SOLVES

Every screen that named a token showed a mint address. Positions,
decisions, the activity feed and the holdings panel all rendered
`6ZoSxWMinhAyTsPiCu119G71QoCaHZKAANxpnYWrpump` because
`token_symbol` was NULL on every row that had one — the `tokens` table
existed from the first migration and nothing had ever written to it.

Nothing in the pipeline learns a symbol. A swap gives us mint addresses
and amounts; the name lives in token metadata nobody was fetching. So
this module fetches it.

WHERE THE DATA COMES FROM, AND WHY NOT HELIUS

Jupiter's public token search. Free, no API key, and — the deciding
property — it does not spend Helius credits. Those are finite, and on
the free plan exhaustible: this deployment reached 1,000,000/1,000,000
and the WebSocket the copy loop depends on began returning 429. A symbol
lookup is cosmetic; the event stream is not. Cosmetic work must not
compete for the scarce resource.

It is also the same host already used for swap quotes, so this adds no
new dependency to the deployment.

WHY A DATABASE CACHE AND NOT AN IN-PROCESS DICT

A symbol is effectively immutable and the dashboard polls every two
seconds. An in-process dict would refetch the whole working set on every
restart and would not be shared between the API process and the workers.
The `tokens` row is written once and read forever after.

FAILURE IS ALWAYS PARTIAL, NEVER FATAL

A name is decoration. If Jupiter is slow, rate-limited or down, callers
get whatever is cached and NULL for the rest, and the UI falls back to
the mint address it was already showing. Nothing in this module raises
into a request path, because no view should fail to render a position
because a cosmetic lookup timed out.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger, safe_error
from app.models.token import Token

logger = get_logger(__name__)

#: Jupiter's public token search. Accepts comma-separated mints and
#: returns one object per resolved token.
_SEARCH_URL = "https://lite-api.jup.ag/tokens/v2/search"

#: Mints per request. The endpoint accepts a comma-separated list; this
#: keeps a URL well inside any sane length limit and bounds the blast
#: radius of one failed call.
_CHUNK = 40

#: How long a cached row is trusted before we look again.
#:
#: Symbols do not change, so this is not really about staleness — it is
#: about a token that was UNRESOLVABLE when first seen. A brand-new
#: pump.fun mint often is not indexed for a few minutes, and without a
#: retry window its row would stay NULL permanently. A day is long
#: enough to cost nothing and short enough that a token which becomes
#: listable is picked up.
_RETRY_UNRESOLVED_AFTER = timedelta(days=1)

_HTTP_TIMEOUT = 12.0


#: Characters that occupy no visible width. A symbol made only of these
#: renders as an empty cell.
_INVISIBLE = (
    "\u0000\u0009\u000a\u000b\u000c\u000d\u0020"
    "\u00a0\u1160\u3164\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u200b\u200c\u200d\u2028"
    "\u2029\u202f\u205f\u2800\u3000\ufeff\uffa0"
)


def clean_symbol(value: Optional[str]) -> Optional[str]:
    """A symbol safe to render, or None to fall back to the address.

    TOKEN SYMBOLS ARE ATTACKER-CONTROLLED. Anyone can mint a token and
    name it anything, and the wallets this product watches receive
    airdropped spam constantly. Observed on a real monitored wallet:
    `UNCIHLL`, `NOTlHNG`, `GP̵S` (a combining overlay), and one symbol
    consisting solely of U+3164 HANGUL FILLER — invisible, so the row
    rendered with a blank name and looked broken rather than hostile.

    Two rules, and deliberately only two:

      1. A symbol with no visible characters is not a symbol. Returning
         None makes the caller fall back to the mint address, which is
         the honest thing to show.
      2. Length is capped. The column allows 32 and a table cell does
         not; an over-long symbol is truncated rather than allowed to
         break the layout.

    NOT sanitised: lookalike and impersonating names. `USDT` from an
    unknown mint is indistinguishable from real USDT by string
    inspection, and a blocklist of confusable characters would reject
    legitimate non-Latin names. The defence for impersonation is that
    every screen shows the mint address next to the symbol — identity
    comes from the address, and the symbol is only a label.

    React escapes markup, so this is about legibility, not injection.
    """
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if all(ch in _INVISIBLE for ch in stripped):
        return None
    return stripped[:32]


#: Schemes an icon URL may use. Everything else is refused.
_ALLOWED_ICON_SCHEMES = ("https://",)


def clean_icon(value: Optional[str]) -> Optional[str]:
    """An icon URL safe to hand a browser, or None.

    Icon URLs are attacker-controlled in the same way symbols are: the
    host is chosen by whoever minted the token. In practice they are IPFS
    gateway links, but nothing forces that.

    HTTPS ONLY, and that is the whole check that matters.

      * `http://` would be blocked as mixed content on an HTTPS dashboard
        anyway, so storing it just produces a broken image later.
      * `data:` can carry a megabyte of base64 into a column bounded at
        512 and would be truncated into a corrupt URI.
      * anything else — `javascript:`, `file:`, a bare path — has no
        legitimate meaning in an <img src> and is refused rather than
        stored for a future reader to trust.

    NOT validated: whether the host is reputable, or whether the image is
    what it claims. That cannot be decided here. The mitigations live
    where the URL is used — the browser is told to send no referrer, the
    element is size-bounded, and a load failure falls back to the
    symbol — because those work regardless of who the host turns out to
    be.
    """
    if not value:
        return None
    url = value.strip()
    if not url.lower().startswith(_ALLOWED_ICON_SCHEMES):
        return None
    if len(url) > 512:
        # Bounded by the column. Truncating a URL yields a broken one, so
        # refuse instead of storing something that cannot work.
        return None
    return url


def _looks_like_mint(value: Optional[str]) -> bool:
    """Cheap sanity check before spending a request on a string.

    Test fixtures use addresses like "TOK" and "TestWallet". Sending
    those to a token API wastes a call to be told nothing, every time.
    """
    return bool(value) and 32 <= len(value) <= 44


async def _fetch_chunk(
    client: httpx.AsyncClient, mints: Sequence[str],
) -> List[dict]:
    resp = await client.get(_SEARCH_URL, params={"query": ",".join(mints)})
    resp.raise_for_status()
    body = resp.json()
    return body if isinstance(body, list) else []


async def _fetch_from_provider(mints: Sequence[str]) -> Dict[str, dict]:
    """Resolve as many mints as possible. Never raises."""
    out: Dict[str, dict] = {}
    chunks = [
        list(mints[i:i + _CHUNK]) for i in range(0, len(mints), _CHUNK)
    ]

    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            results = await asyncio.gather(
                *(_fetch_chunk(client, c) for c in chunks),
                return_exceptions=True,
            )
    except Exception as exc:                            # noqa: BLE001
        logger.warning("Token metadata lookup failed", error=safe_error(exc))
        return out

    for result in results:
        # One failed chunk must not discard the ones that succeeded.
        if isinstance(result, BaseException):
            logger.warning(
                "Token metadata chunk failed", error=safe_error(result),
            )
            continue
        for item in result:
            mint = item.get("id")
            if mint:
                out[mint] = item

    return out


async def resolve_tokens(
    db: AsyncSession, mints: Iterable[str],
) -> Dict[str, dict]:
    """Symbol/name/decimals for each mint, from cache or the provider.

    Returns a mapping of mint -> {symbol, name, decimals, icon}. A mint that
    could not be resolved is simply absent, so callers keep their
    existing fallback to the address.

    `icon` is an https URL to the token's image, or None. It lives in
    its own `logo_uri` column (migration 0019) rather than in
    `metadata_uri`, which means the Metaplex metadata DOCUMENT — one
    column cannot mean both a JSON file and a PNG without every reader
    having to guess which it got.

    COMMITS ITS OWN WRITES, and takes an `AsyncSession` only to read the
    cache. The cache fill is incidental to whatever the caller was doing
    — a read endpoint should not acquire a write transaction because it
    happened to see a new token — so the upsert runs in its own session
    and a failure there cannot roll back the caller's work.
    """
    wanted = {m for m in mints if _looks_like_mint(m)}
    if not wanted:
        return {}

    rows = (await db.execute(
        select(Token).where(Token.address.in_(wanted))
    )).scalars().all()

    resolved: Dict[str, dict] = {}
    stale_cutoff = datetime.now(timezone.utc) - _RETRY_UNRESOLVED_AFTER
    cached_addresses = set()

    for row in rows:
        cached_addresses.add(row.address)
        cached_symbol = clean_symbol(row.symbol)
        if cached_symbol:
            resolved[row.address] = {
                "symbol": cached_symbol,
                "name": row.name,
                "decimals": row.decimals,
                "icon": clean_icon(row.logo_uri),
            }

    # Ask about anything we have never seen, plus anything we have seen
    # but failed to name and have not retried recently.
    unresolved_recently_tried = {
        row.address for row in rows
        if not row.symbol
        and row.updated_at is not None
        and row.updated_at.replace(tzinfo=timezone.utc) > stale_cutoff
    }
    to_fetch = sorted(
        (wanted - set(resolved)) - unresolved_recently_tried
    )
    if not to_fetch:
        return resolved

    fetched = await _fetch_from_provider(to_fetch)

    now = datetime.now(timezone.utc)
    records = []
    for mint in to_fetch:
        item = fetched.get(mint)
        records.append({
            "address": mint,
            "symbol": clean_symbol((item or {}).get("symbol")),
            "name": (item or {}).get("name"),
            "decimals": (item or {}).get("decimals"),
            "logo_uri": clean_icon((item or {}).get("icon")),
            # `…pump` is the pump.fun mint suffix. Recorded because the
            # product is pump.fun-centric and the column already exists;
            # it is a naming convention, not a guarantee, and nothing
            # trades on it.
            "is_pump_fun": mint.endswith("pump"),
            "updated_at": now,
        })
        cleaned = clean_symbol((item or {}).get("symbol"))
        if cleaned:
            resolved[mint] = {
                "symbol": cleaned,
                "name": item.get("name"),
                "decimals": item.get("decimals"),
                "icon": clean_icon(item.get("icon")),
            }

    # A row is written even when the lookup FAILED, with a null symbol.
    # That row is the record of "we asked and got nothing", which is what
    # `_RETRY_UNRESOLVED_AFTER` measures against — without it, an
    # unlistable token would be re-requested on every single poll.
    await _cache(records)
    return resolved


async def _cache(records: List[dict]) -> None:
    """Upsert token rows in an INDEPENDENT session. Never raises."""
    if not records:
        return

    import app.core.database as _database

    try:
        async with _database.async_session_factory() as db:
            stmt = pg_insert(Token).values(records)
            await db.execute(stmt.on_conflict_do_update(
                index_elements=["address"],
                set_={
                    "symbol": stmt.excluded.symbol,
                    "name": stmt.excluded.name,
                    "decimals": stmt.excluded.decimals,
                    "logo_uri": stmt.excluded.logo_uri,
                    "is_pump_fun": stmt.excluded.is_pump_fun,
                    "updated_at": stmt.excluded.updated_at,
                },
            ))
            await db.commit()
    except Exception as exc:                            # noqa: BLE001
        # The cache is an optimisation. Losing a write costs one repeat
        # lookup, which is not worth failing a request over.
        logger.warning("Token metadata cache write failed",
                       error=safe_error(exc))


def symbol_for(resolved: Dict[str, dict], mint: Optional[str]) -> Optional[str]:
    """Symbol for `mint`, or None. Convenience for response builders."""
    if not mint:
        return None
    return (resolved.get(mint) or {}).get("symbol")
