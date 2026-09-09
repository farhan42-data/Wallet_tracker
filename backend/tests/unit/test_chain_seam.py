"""The chain seam: Phase 0 of the Robinhood Chain migration.

Two properties, and they pull in opposite directions — which is why
they are both tested.

  1. NOTHING ABOUT SOLANA CHANGED. The seam is only worth having if it
     is invisible today. `validate_address(..., SOLANA)` must give the
     same answer as the function that has always validated addresses,
     character for character, including the error text a user reads.

  2. THE EVM SIDE ACTUALLY WORKS. A seam with a stub behind it proves
     nothing about whether a second chain can be added. The EVM
     validator is real and tested here against addresses that are
     wrong in the specific ways users get them wrong.

There is deliberately no test that the system can TALK to Robinhood
Chain. It cannot, and Phase 0 does not claim it can.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.blockchain.chains import (
    DEFAULT_CHAIN, EVM_CHAIN_IDS, Chain, native_symbol,
    transaction_id_label, validate_address,
)
from app.services.blockchain.providers import ParsedTransaction
from app.services.wallets.provenance import validate_new_address

REAL_SOLANA = "Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn"
REAL_EVM = "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984"


class TestSolanaBehaviourIsUnchanged:
    """The seam must be invisible on the chain we actually run on."""

    @pytest.mark.parametrize("address", [
        REAL_SOLANA,
        "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
        "",
        "   ",
        "short",
        "0Ol1contains-base58-excluded-characters00",
        "1" * 44,
    ])
    def test_agrees_with_the_existing_validator(self, address):
        """Same verdict AND same message as `validate_new_address`.

        The message matters as much as the boolean: it is shown to the
        person who typed the address, and it is the part a refactor
        silently degrades.
        """
        seam_ok, seam_err = validate_address(address, Chain.SOLANA)
        old_ok, old_err = validate_new_address(address)

        assert seam_ok == old_ok, (
            f"Verdict diverged for {address!r}: seam says {seam_ok}, the "
            f"existing validator says {old_ok}. The seam must not change "
            f"which addresses this system accepts."
        )
        if not seam_ok:
            assert seam_err == old_err, (
                f"Error text diverged for {address!r}. This string is "
                f"shown to a user, so a refactor that changes it is a "
                f"behaviour change even though the boolean matches."
            )

    def test_the_default_chain_is_still_solana(self):
        """A deployment must not silently become an EVM deployment."""
        assert DEFAULT_CHAIN is Chain.SOLANA
        assert validate_address(REAL_SOLANA)[0] is True

    def test_base58_is_not_reimplemented(self):
        """One definition of base58, not two.

        The seam delegates to `provenance.decode_base58_length`. A
        second copy would be free to drift — the same defect this
        project fixed for decisions, where the live path and the
        backtest each had their own idea of what a COPY was.
        """
        import inspect

        from app.services.blockchain import chains

        source = inspect.getsource(chains)
        assert "decode_base58_length" in source
        assert "* 58 +" not in source, (
            "chains.py appears to implement base58 decoding itself. It "
            "must delegate to provenance.py so the two cannot disagree."
        )


class TestEvmValidation:
    """Real, not a stub — a stub would prove nothing about phase 1."""

    def test_a_real_evm_address_is_accepted(self):
        ok, err = validate_address(REAL_EVM, Chain.ROBINHOOD)
        assert ok is True and err is None

    def test_lowercase_is_accepted(self):
        """EIP-55 checksum casing is NOT enforced, deliberately.

        Explorers, wallets and APIs routinely hand out lowercased
        addresses, so rejecting them would reject correct input from
        most places a user copies one.
        """
        assert validate_address(REAL_EVM.lower(), Chain.ROBINHOOD)[0] is True

    @pytest.mark.parametrize("address,expect_in_error", [
        (REAL_SOLANA, "0x"),
        ("0x" + "a" * 39, "40 hex"),
        ("0x" + "a" * 41, "40 hex"),
        ("0x" + "z" * 40, "hexadecimal"),
        ("0x" + "0" * 40, "zero address"),
        ("", "required"),
    ])
    def test_rejections_explain_themselves(self, address, expect_in_error):
        ok, err = validate_address(address, Chain.ROBINHOOD)
        assert ok is False
        assert expect_in_error in err, (
            f"Rejected {address!r} with {err!r}, which does not mention "
            f"{expect_in_error!r}. The message is read by the person who "
            f"typed the address."
        )

    def test_a_solana_address_on_an_evm_chain_says_so(self):
        """The most likely real mistake gets the most specific message."""
        _, err = validate_address(REAL_SOLANA, Chain.ROBINHOOD)
        assert "Solana" in err

    def test_chain_ids_are_recorded(self):
        """EIP-155 binds a signature to a chain id.

        That is what stops a transaction signed for testnet being
        replayed on mainnet, so these values are a safety boundary and
        are asserted rather than left to a future typo.
        """
        assert EVM_CHAIN_IDS["robinhood-mainnet"] == 4663
        assert EVM_CHAIN_IDS["robinhood-testnet"] == 46630


class TestVocabulary:
    def test_native_symbol_per_chain(self):
        assert native_symbol(Chain.SOLANA) == "SOL"
        assert native_symbol(Chain.ROBINHOOD) == "ETH"

    def test_transaction_id_label_matches_the_explorer(self):
        assert transaction_id_label(Chain.SOLANA) == "signature"
        assert transaction_id_label(Chain.ROBINHOOD) == "transaction hash"


class TestParsedTransactionAliases:
    """Neutral names read the same values. Nothing was renamed."""

    def _tx(self):
        return ParsedTransaction(
            signature="sig", slot=7,
            block_time=datetime.now(timezone.utc), success=True,
            fee_sol=0.0012, transaction_type="SWAP", is_swap=True,
            value_sol=0.5, dex="PUMP_AMM", program_id="prog",
        )

    def test_construction_is_unchanged(self):
        """Six test files construct this. None of them may need editing."""
        tx = self._tx()
        assert tx.signature == "sig"
        assert tx.slot == 7
        assert tx.fee_sol == 0.0012

    @pytest.mark.parametrize("neutral,legacy", [
        ("tx_id", "signature"),
        ("block_number", "slot"),
        ("fee_native", "fee_sol"),
        ("value_native", "value_sol"),
        ("venue", "dex"),
        ("contract_address", "program_id"),
    ])
    def test_alias_returns_the_same_value(self, neutral, legacy):
        tx = self._tx()
        assert getattr(tx, neutral) == getattr(tx, legacy)

    def test_aliases_are_read_only(self):
        """They are a reading vocabulary, not a second way to set state.

        If both could be written, two writers could disagree about the
        same value and the object would have no single truth.
        """
        tx = self._tx()
        with pytest.raises(AttributeError):
            tx.tx_id = "other"
