"""No raw exception text reaches an operator-visible sink (Phase B).

A previous security pass covered the HTTP response boundary and the log
processor. It did not cover every PERSISTED sink. Two were still writing
raw exception text into `SystemEvent`, which the activity API serves:

    ingest.py       message=f"Ingestion failed for {addr}…: {e}"
    worker/jobs.py  f"Pipeline failed: {e}"  and  {"error": str(e)}

`SystemEvent` rows are outside the structlog scrubber's reach — that
processor protects log RECORDS, not database columns — so a provider
exception carrying `?api-key=…` was persisted verbatim and served.

These inject a realistic credentialled exception and assert against every
sink by name.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select, text

import app.core.database as db_module
from app.core.config import settings
from app.models.system import SystemEvent
from app.models.wallet import TrackedWallet, WalletStatus
from tests.integration.namespace import create_namespace, destroy_namespace

pytestmark = pytest.mark.asyncio

SENTINEL = "sk-SINK-SENTINEL-A1b2C3d4E5f6G7h8"


def credentialled_exception() -> Exception:
    """A provider error whose message embeds the credentialled URL.

    This is the real shape: httpx builds the request URL from the params
    and puts it in the exception's own message.
    """
    request = httpx.Request(
        "GET", f"https://api.helius.xyz/v0/addresses/X/transactions"
                f"?api-key={SENTINEL}"
    )
    return httpx.HTTPStatusError(
        f"Server error '500 Internal Server Error' for url '{request.url}'",
        request=request,
        response=httpx.Response(500, request=request),
    )


@pytest.fixture(autouse=True)
def _sentinel_key(monkeypatch):
    monkeypatch.setattr(settings, "HELIUS_API_KEY", SENTINEL)


async def _wallet(ns) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        w = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address, label="sink",
            status=WalletStatus.INGESTING, wallet_type="FIXTURE",
            is_active=True, history_ingested=False, total_transactions=0,
        )
        db.add(w)
        await db.commit()
        return w.id


class ExplodingProvider:
    def __init__(self, exc):
        self.exc = exc

    async def iter_wallet_history(self, *a, **kw):
        raise self.exc
        yield  # pragma: no cover

    async def close(self):
        return None


class TestPersistedSinks:
    async def test_system_event_message_and_details_are_scrubbed(self):
        """B3 + B4 — the sinks that were still raw."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            from app.models.wallet import TrackedWallet as TW
            from app.services.ingestion.ingest import ingest_wallet_history

            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TW).where(TW.id == wid)
                )).scalar_one()
                await ingest_wallet_history(
                    db, wallet, max_transactions=10,
                    provider=ExplodingProvider(credentialled_exception()),
                )
                await db.commit()

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(
                    select(SystemEvent.message, SystemEvent.details)
                    .where(SystemEvent.source == "ingestion")
                    .order_by(SystemEvent.created_at.desc()).limit(5)
                )).all()

            assert rows, "no SystemEvent was written for the failure"
            for message, details in rows:
                assert SENTINEL not in (message or ""), (
                    "the API key was persisted into SystemEvent.message"
                )
                assert SENTINEL not in repr(details or {}), (
                    "the API key was persisted into SystemEvent.details"
                )
        finally:
            await destroy_namespace(ns)

    async def test_wallet_last_ingestion_error_is_scrubbed(self):
        """B2's sibling — the column the UI shows as a failure reason."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            from app.models.wallet import TrackedWallet as TW
            from app.services.ingestion.ingest import ingest_wallet_history

            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TW).where(TW.id == wid)
                )).scalar_one()
                await ingest_wallet_history(
                    db, wallet, max_transactions=10,
                    provider=ExplodingProvider(credentialled_exception()),
                )
                await db.commit()

            async with db_module.async_session_factory() as db:
                err = (await db.execute(text(
                    "SELECT last_ingestion_error FROM tracked_wallets "
                    " WHERE id = :w"
                ), {"w": wid})).scalar()
            assert SENTINEL not in (err or ""), (
                "the API key was persisted into last_ingestion_error"
            )
            assert err, "the failure reason was erased entirely"
        finally:
            await destroy_namespace(ns)

    async def test_ingestion_job_last_error_is_scrubbed(self):
        """B2 — proven again through the durable job path."""
        from app.services.ingestion.queue import request_ingestion
        from app.services.ingestion.worker import run_ingestion_once
        from app.services.ingestion.queue import new_ingestion_worker_id

        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            async with db_module.async_session_factory() as db:
                await request_ingestion(
                    db, wallet_id=wid, wallet_address=ns.wallet_address
                )
                await db.commit()

            await run_ingestion_once(
                new_ingestion_worker_id(),
                ExplodingProvider(credentialled_exception()),
            )
            async with db_module.async_session_factory() as db:
                row = (await db.execute(text(
                    "SELECT last_error, terminal_reason FROM ingestion_jobs "
                    " WHERE wallet_id = :w"
                ), {"w": wid})).one_or_none()
            assert row is not None
            assert SENTINEL not in (row[0] or ""), (
                "the API key was persisted into ingestion_jobs.last_error"
            )
            assert SENTINEL not in (row[1] or "")
        finally:
            await destroy_namespace(ns)


class TestRemoteSinks:
    async def test_the_activity_api_does_not_serve_the_sentinel(self):
        """B1 — SystemEvents are served remotely; the whole payload."""
        from httpx import ASGITransport, AsyncClient

        from app.main import app
        from app.models.wallet import TrackedWallet as TW
        from app.services.ingestion.ingest import ingest_wallet_history

        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TW).where(TW.id == wid)
                )).scalar_one()
                await ingest_wallet_history(
                    db, wallet, max_transactions=10,
                    provider=ExplodingProvider(credentialled_exception()),
                )
                await db.commit()

            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as c:
                for path in ("/api/activity", "/api/health/detailed"):
                    resp = await c.get(path)
                    assert SENTINEL not in resp.text, (
                        f"{path} served the API key"
                    )
        finally:
            await destroy_namespace(ns)

    async def test_the_job_endpoint_does_not_serve_the_sentinel(self):
        from httpx import ASGITransport, AsyncClient

        from app.main import app
        from app.services.ingestion.queue import (
            new_ingestion_worker_id, request_ingestion,
        )
        from app.services.ingestion.worker import run_ingestion_once

        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            async with db_module.async_session_factory() as db:
                await request_ingestion(
                    db, wallet_id=wid, wallet_address=ns.wallet_address
                )
                await db.commit()
            await run_ingestion_once(
                new_ingestion_worker_id(),
                ExplodingProvider(credentialled_exception()),
            )

            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as c:
                resp = await c.get(f"/api/wallets/{wid}/job")
            assert SENTINEL not in resp.text, (
                "the job endpoint served the API key in last_error"
            )
        finally:
            await destroy_namespace(ns)
