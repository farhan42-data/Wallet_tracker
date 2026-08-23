"""No correctness path may read the obsolete process-local registry.

Pure source inspection — no database, no event loop — so it lives here
rather than under the integration module's `pytestmark = asyncio`.

This is the BACKSTOP. The behavioural guarantees are in
`tests/integration/test_ingestion_authority.py`, which poisons
`jobs._running` with a contradictory value and requires the durable
answer. This test catches a new caller at review time instead of by a
subtle race.
"""

from __future__ import annotations

import os
import re

import pytest


class TestNoProcessLocalIngestionAuthority:
    """Fails if a correctness path starts reading the obsolete registry.

    Behavioural where it can be: the tests above poison the registry and
    require the durable answer. This one is the backstop — it asserts
    that the correctness modules do not even reference it, so a new
    caller is caught at review time rather than by a subtle race.
    """

    @pytest.mark.parametrize("module_path", [
        "app/api/routes/wallets.py",
        "app/services/wallets/lifecycle.py",
        "app/services/ingestion/queue.py",
        "app/services/ingestion/worker.py",
        "app/services/wallets/status.py",
    ])
    def test_correctness_paths_do_not_call_the_obsolete_registry(
        self, module_path
    ):
        import os
        import re

        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)
        )))
        source = open(os.path.join(root, module_path)).read()
        # Strip docstrings/comments: explaining what was replaced is fine.
        code = re.sub(r'""".*?"""', "", source, flags=re.S)
        code = re.sub(r"#.*", "", code)

        for banned in (
            "jobs.job_status", "jobs.request_cancel", "jobs.is_cancelled",
            "jobs._running",
        ):
            assert banned not in code, (
                f"{module_path} calls {banned} — durable ingestion "
                f"correctness must not depend on a process-local registry"
            )
