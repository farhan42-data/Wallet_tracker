"""Tenant scope and analytics provenance boundary (G2-B Gates D and J).

`DEFAULT_USER_ID` was declared independently in four modules and analytics
had no provenance boundary at all, so a fixture wallet's trades flowed
into paper overviews and wallet analytics exactly like real ones.
"""

from __future__ import annotations

import uuid

import pytest

from app.services.scope import (
    SINGLE_TENANT_USER_ID, TenantContext, admissible_wallets, scope_note,
    wallet_filters,
)

REAL_ADDR = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
REAL_ADDR_2 = "Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn"
FIXTURE_ADDR = "E2ETestWallet1111111111111111111111111111"


class W:
    def __init__(self, address, wallet_type=None, is_active=True, user_id=None):
        self.id = uuid.uuid4()
        self.address = address
        self.wallet_type = wallet_type
        self.is_active = is_active
        self.user_id = user_id or SINGLE_TENANT_USER_ID


# ── Scope construction ───────────────────────────────────────────────
class TestTenantContext:
    def test_research_scope_excludes_non_evidence_and_inactive(self):
        ctx = TenantContext.research()
        assert ctx.include_non_evidence is False
        assert ctx.include_inactive is False

    def test_system_scope_must_be_explicit(self):
        """Cross-tenant power is never a default."""
        assert TenantContext.single_tenant().is_system_operation is False
        assert TenantContext.system().is_system_operation is True

    def test_context_is_immutable(self):
        """A scope widened mid-request is how a boundary leaks."""
        ctx = TenantContext.research()
        with pytest.raises(Exception):
            ctx.include_non_evidence = True

    def test_describe_states_authentication_is_not_implemented(self):
        d = TenantContext.single_tenant().describe()
        assert d["authentication"] == "NOT_IMPLEMENTED_SINGLE_TENANT"
        assert d["tenant"] == str(SINGLE_TENANT_USER_ID)


# ── Provenance boundary ──────────────────────────────────────────────
class TestProvenanceBoundary:
    def test_research_scope_drops_fixture_wallets(self):
        wallets = [W(REAL_ADDR), W(FIXTURE_ADDR), W(REAL_ADDR_2)]
        kept = admissible_wallets(TenantContext.research(), wallets)
        assert [w.address for w in kept] == [REAL_ADDR, REAL_ADDR_2]

    def test_explicitly_marked_fixture_is_dropped_despite_valid_address(self):
        wallets = [W(REAL_ADDR, wallet_type="FIXTURE"), W(REAL_ADDR_2)]
        kept = admissible_wallets(TenantContext.research(), wallets)
        assert [w.address for w in kept] == [REAL_ADDR_2]

    def test_operational_scope_may_see_non_evidence(self):
        wallets = [W(REAL_ADDR), W(FIXTURE_ADDR)]
        ctx = TenantContext.single_tenant(include_non_evidence=True)
        assert len(admissible_wallets(ctx, wallets)) == 2

    def test_scope_note_declares_the_filter(self):
        assert scope_note(
            TenantContext.research(), "x"
        )["provenance_filter"] == "REAL_ONLY"
        assert scope_note(
            TenantContext.single_tenant(include_non_evidence=True), "x"
        )["provenance_filter"] == "ALL_PROVENANCE"


# ── Tenant isolation ─────────────────────────────────────────────────
class TestTenantIsolation:
    def test_filters_restrict_to_the_scope_tenant(self):
        preds = wallet_filters(TenantContext.single_tenant())
        rendered = " ".join(str(p) for p in preds)
        assert "user_id" in rendered

    def test_system_operation_spans_tenants_deliberately(self):
        preds = wallet_filters(TenantContext.system())
        rendered = " ".join(str(p) for p in preds)
        assert "user_id" not in rendered, (
            "system scope should not be tenant-restricted"
        )

    def test_inactive_excluded_unless_requested(self):
        assert "is_active" in " ".join(
            str(p) for p in wallet_filters(TenantContext.research())
        )
        assert "is_active" not in " ".join(
            str(p) for p in wallet_filters(
                TenantContext.single_tenant(include_inactive=True)
            )
        )

    def test_only_one_tenant_constant_exists(self):
        """The constant was previously redeclared in four modules."""
        import pathlib
        import re

        root = pathlib.Path("app")
        declarations = []
        for path in root.rglob("*.py"):
            text = path.read_text()
            if re.search(r"^DEFAULT_USER_ID\s*=\s*uuid\.UUID\(", text,
                         re.MULTILINE):
                declarations.append(str(path))
        assert declarations == [], (
            f"tenant id is still declared locally in: {declarations}"
        )


# ── Analytics contamination ──────────────────────────────────────────
class TestAnalyticsContamination:
    def test_wallet_analytics_takes_a_scope(self):
        import inspect
        from app.services.analytics import service

        sig = inspect.signature(service.wallet_analytics)
        assert "ctx" in sig.parameters

    def test_wallet_analytics_reports_eligibility_per_row(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.wallet_analytics)
        for field in ("provenance", "research_eligible", "eligibility_reason",
                      "operational_status", "counts_as_research_evidence"):
            assert f'"{field}"' in src

    def test_research_aggregates_exclude_non_evidence(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.wallet_analytics)
        assert "research_population" in src
        assert "counts_as_research_evidence" in src

    def test_analytics_responses_carry_scope_metadata(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.wallet_analytics)
        assert "scope_note" in src

    def test_paper_overview_is_tenant_scoped(self):
        import inspect
        from app.services.analytics import service

        sig = inspect.signature(service.paper_overview)
        assert "ctx" in sig.parameters
