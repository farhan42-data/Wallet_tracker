"""A token symbol is attacker-controlled text. Treat it as such.

Anyone can mint an SPL token and name it anything, and the wallets this
product monitors receive airdropped spam constantly. These are not
hypotheticals — every case below was observed in the token accounts of
one real monitored wallet:

    UNCIHLL          lookalike of a real project
    NOTlHNG          capital-I / lowercase-l substitution
    GP̵S             a combining overlay character
    U+3164           HANGUL FILLER — occupies width, renders as nothing

The last one is the one that matters here. A symbol made entirely of
invisible characters is not a name: it renders as an empty cell, so the
row looks broken rather than suspicious, and the reader has no idea
which token they are looking at.

WHAT IS DELIBERATELY NOT DEFENDED AGAINST

Impersonation. A token calling itself `USDT` from an unknown mint cannot
be distinguished from real USDT by inspecting the string, and a
blocklist of confusable characters would reject legitimate non-Latin
symbols. The defence is structural instead: every screen shows the mint
address beside the symbol. Identity is the address; the symbol is a
label. A test that asserted "no lookalikes get through" would be
asserting something the function cannot deliver.
"""

from __future__ import annotations

import pytest

from app.services.tokens.metadata import clean_icon, clean_symbol


class TestInvisibleSymbolsAreRefused:
    """The blank-row case. Fall back to the address instead."""

    @pytest.mark.parametrize("value,label", [
        ("ㅤ", "HANGUL FILLER — seen on a real airdropped token"),
        ("​", "zero-width space"),
        ("​‌‍", "zero-width joiners only"),
        (" ", "non-breaking space"),
        ("⠀", "braille blank"),
        ("   ", "ordinary spaces"),
        ("", "empty string"),
        (None, "absent"),
    ])
    def test_invisible_or_blank_becomes_none(self, value, label):
        assert clean_symbol(value) is None, (
            f"{label} was accepted as a symbol. Rendered in a table it "
            f"produces an empty cell, which reads as a broken row rather "
            f"than an unnamed token — the caller must fall back to the "
            f"mint address instead."
        )


class TestLegitimateSymbolsSurvive:
    """The guard must not become so strict it rejects real tokens."""

    @pytest.mark.parametrize("value,expected", [
        ("CVSHLD", "CVSHLD"),
        ("$CVNT", "$CVNT"),
        ("  PEPE  ", "PEPE"),
        ("Ovllama", "Ovllama"),
        # Non-Latin names are legitimate and must not be filtered.
        ("柴犬", "柴犬"),
        ("КОТ", "КОТ"),
        # A symbol containing an invisible character alongside visible
        # ones is still readable; only wholly-invisible is refused.
        ("PE​PE", "PE​PE"),
    ])
    def test_kept(self, value, expected):
        assert clean_symbol(value) == expected


class TestLengthIsBounded:
    def test_truncated_to_column_width(self):
        """`Token.symbol` is String(32); a longer value would raise."""
        out = clean_symbol("A" * 200)
        assert out is not None
        assert len(out) == 32, (
            "An over-long symbol must be truncated. The database column "
            "is String(32), so an untruncated value raises "
            "StringDataRightTruncationError on the cache write — the same "
            "class of defect as the mark_quality overflow."
        )


class TestImpersonationIsNotClaimedToBeHandled:
    """Guards the docstring's honesty, not the code's behaviour.

    `USDT` from an unknown mint passes, and should: this function cannot
    tell it from the real one. If someone later 'fixes' that here, this
    test fails and points them at the address-beside-symbol rule instead
    of a blocklist that would reject legitimate names.
    """

    def test_lookalikes_pass_through_by_design(self):
        assert clean_symbol("USDT") == "USDT"
        assert clean_symbol("NOTlHNG") == "NOTlHNG"
        assert clean_symbol("UNCIHLL") == "UNCIHLL"


class TestIconUrlsAreRestrictedToHttps:
    """An icon URL is chosen by whoever minted the token.

    Observed hosts on this deployment's own data: `ipfs.io`,
    `api.vortexdeployer.com`, `metadata.j7tracker.io`. None are ours,
    and any of them may be hostile, dead, or enormous.
    """

    def test_https_is_kept(self):
        url = "https://ipfs.io/ipfs/Qmceg5R7gb89p8wQ8Dmps9mePtJnAZnMt1m"
        assert clean_icon(url) == url

    @pytest.mark.parametrize("value,why", [
        ("http://example.com/i.png",
         "plain http is blocked as mixed content on an https dashboard, "
         "so storing it only produces a broken image later"),
        ("data:image/png;base64," + "A" * 900,
         "a data URI can exceed the 512-char column and would be stored "
         "truncated, i.e. corrupt"),
        ("javascript:alert(1)", "no legitimate meaning in an img src"),
        ("//evil.example/x.png", "protocol-relative, scheme unknowable"),
        ("/local/path.png", "relative paths resolve against OUR origin"),
        ("", "empty"),
        (None, "absent"),
    ])
    def test_refused(self, value, why):
        assert clean_icon(value) is None, f"accepted {value!r}: {why}"

    def test_overlong_https_is_refused_not_truncated(self):
        """The column is String(512); a cut URL is a broken URL.

        Truncating would store something that can never load, and which
        looks valid to every later reader. Refusing means the UI falls
        back to the symbol, which works.
        """
        assert clean_icon("https://x.example/" + "a" * 600) is None
