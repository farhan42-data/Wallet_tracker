"""Tenant and data-scope context (G2-B Gates D and J).

Two problems shared one cause.

`DEFAULT_USER_ID` was declared independently in four modules, so "which
tenant am I serving" was a local decision made repeatedly. And analytics
had no provenance boundary at all — a fixture wallet's trades flowed into
paper overviews and wallet analytics exactly like real ones.

Both are the same missing abstraction: a request has a SCOPE, and every
tenant- or evidence-sensitive query must be built from it rather than
from a module-level constant.

This is deliberately NOT authentication. It is the seam authentication
will attach to: when real auth arrives, `TenantContext.from_request`
gains a user id from the session instead of the single-tenant default,
and no service changes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Optional, List, Any

# The single declaration. Nothing else may define this.
SINGLE_TENANT_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")

# Provenance values admissible as evidence. Mirrors wallets.provenance but
# is stated here so scope decisions read in one place.
EVIDENCE_PROVENANCE = ("REAL",)


@dataclass(frozen=True)
class TenantContext:
    """Who the caller is, and what they are allowed to see.

    Frozen because a scope must not be mutated mid-request — widening it
    halfway through a query chain is exactly how a boundary leaks.
    """

    user_id: uuid.UUID
    #: Whether this scope may read data that is not research evidence
    #: (fixtures, synthetic, demo). Operational views may; research and
    #: analytics may not.
    include_non_evidence: bool = False
    #: Whether removed-from-tracking wallets are visible.
    include_inactive: bool = False
    #: Set when the caller is a system-level maintenance operation that
    #: legitimately spans tenants. Must be explicit and is never a default.
    is_system_operation: bool = False

    @classmethod
    def single_tenant(cls, **kw) -> "TenantContext":
        """The current deployment: one user, no authentication.

        Named so that every call site reads as an explicit acknowledgement
        that this system is single-tenant, rather than silently reaching
        for a global constant.
        """
        return cls(user_id=SINGLE_TENANT_USER_ID, **kw)

    @classmethod
    def system(cls) -> "TenantContext":
        """Cross-tenant maintenance (orphan cleanup, migrations).

        Deliberately separate: a maintenance path that needs to see every
        tenant should say so, not inherit that power by accident.
        """
        return cls(
            user_id=SINGLE_TENANT_USER_ID,
            include_non_evidence=True,
            include_inactive=True,
            is_system_operation=True,
        )

    @classmethod
    def research(cls) -> "TenantContext":
        """Research scope: evidence only, active wallets only."""
        return cls(
            user_id=SINGLE_TENANT_USER_ID,
            include_non_evidence=False,
            include_inactive=False,
        )

    def describe(self) -> dict:
        """Scope metadata attached to responses (G2-B Gate D)."""
        return {
            "tenant": str(self.user_id),
            "includes_non_evidence": self.include_non_evidence,
            "includes_inactive": self.include_inactive,
            "system_operation": self.is_system_operation,
            "authentication": "NOT_IMPLEMENTED_SINGLE_TENANT",
        }


def wallet_filters(ctx: TenantContext) -> List[Any]:
    """SQL predicates restricting TrackedWallet to this scope.

    Provenance is not expressible as a simple column comparison for
    unclassified rows, so it is applied in Python by `admissible_wallets`.
    What is expressible — tenant and active flag — is pushed into SQL.
    """
    from app.models.wallet import TrackedWallet

    preds: List[Any] = []
    if not ctx.is_system_operation:
        preds.append(TrackedWallet.user_id == ctx.user_id)
    if not ctx.include_inactive:
        preds.append(TrackedWallet.is_active == True)  # noqa: E712
    return preds


def admissible_wallets(ctx: TenantContext, wallets) -> list:
    """Filter loaded wallets by provenance according to the scope."""
    from app.services.wallets.provenance import counts_as_evidence

    if ctx.include_non_evidence:
        return list(wallets)
    return [
        w for w in wallets
        if counts_as_evidence(w.address, getattr(w, "wallet_type", None))
    ]


def scope_note(ctx: TenantContext, data_source: str) -> dict:
    """Provenance/scope metadata every analytics response carries.

    Without this a caller cannot tell whether a number covers all wallets,
    real wallets, or research-eligible wallets — and those are three
    different populations that were previously indistinguishable.
    """
    return {
        "data_source": data_source,
        "scope": ctx.describe(),
        "provenance_filter": (
            "ALL_PROVENANCE" if ctx.include_non_evidence
            else "REAL_ONLY"
        ),
    }
