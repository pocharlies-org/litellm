import asyncio
import sys
import types
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone, tzinfo
from typing import Final
from unittest.mock import AsyncMock, MagicMock

import pytest

from litellm.proxy.common_utils import reset_budget_job as reset_budget_job_module
from litellm.proxy.common_utils.reset_budget_job import (
    ResetBudgetJob,
)
from tests.unit.redis.stores.spend_counters_double import FakeSpendCounters


def _window_prisma_client() -> MagicMock:
    client: Final = MagicMock()
    client.db.execute_raw = AsyncMock(return_value=1)
    client.db.litellm_budgettable.update = AsyncMock(return_value=None)
    client.tx.return_value.__aenter__.return_value = client.db
    return client


def _make_reset_budget_windows_job(
    monkeypatch: pytest.MonkeyPatch,
    key_rows: Sequence[Mapping[str, object]],
    team_rows: Sequence[Mapping[str, object]],
    user_rows: Sequence[Mapping[str, object]] = (),
    budget_rows: Sequence[Mapping[str, object]] = (),
) -> tuple[ResetBudgetJob, MagicMock, FakeSpendCounters]:
    """Build a ResetBudgetJob with a fully-mocked prisma client and a fake
    `litellm.proxy.proxy_server` module exposing a stub `spend_counter_store`.

    Returns (job, prisma_client_mock, spend_counter_cache_mock).
    """
    prisma_client: Final = _window_prisma_client()

    async def fake_query_raw(
        query: str,
        *args: object,
        **kwargs: object,  # kwargs-ok: stands in for prisma query_raw
    ) -> Sequence[Mapping[str, object]]:
        # Dispatch by table name in the SQL so a single stub covers both calls.
        if '"LiteLLM_VerificationToken"' in query:
            return key_rows
        if '"LiteLLM_TeamTable"' in query:
            return team_rows
        if '"LiteLLM_UserTable"' in query:
            return user_rows
        if '"LiteLLM_BudgetTable"' in query:
            return budget_rows
        raise AssertionError(f"Unexpected query_raw call: {query}")

    prisma_client.db.query_raw = AsyncMock(side_effect=fake_query_raw)
    prisma_client.db.litellm_budgettable.update = AsyncMock(return_value=None)

    # Stub out litellm.proxy.proxy_server so the in-function
    # `from litellm.proxy.proxy_server import spend_counter_store` resolves
    # without importing the real (heavy) module.
    spend_counter_cache: Final = FakeSpendCounters(redis=None)

    fake_module: Final = types.ModuleType("litellm.proxy.proxy_server")
    fake_module.spend_counter_store = spend_counter_cache.store()
    monkeypatch.setitem(sys.modules, "litellm.proxy.proxy_server", fake_module)

    job: Final = ResetBudgetJob(proxy_logging_obj=MagicMock(), prisma_client=prisma_client)
    return job, prisma_client, spend_counter_cache


class _FrozenClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return _FROZEN_NOW if tz is None else _FROZEN_NOW.astimezone(tz)

    @classmethod
    def utcnow(cls) -> datetime:
        return _FROZEN_NOW.replace(tzinfo=None)


_FROZEN_NOW: Final = _FrozenClock(2024, 6, 15, 10, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def frozen_reset_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    from litellm.proxy.common_utils import timezone_utils

    monkeypatch.setattr(reset_budget_job_module, "datetime", _FrozenClock)
    monkeypatch.setattr(timezone_utils, "datetime", _FrozenClock)
    monkeypatch.setattr(sys.modules[__name__], "datetime", _FrozenClock)
    return _FROZEN_NOW


def test_reset_budget_windows_paginates_key_rows_with_raw_sql(monkeypatch):
    monkeypatch.setattr(reset_budget_job_module, "RESET_BUDGET_JOB_BATCH_SIZE", 2)
    job, prisma_client, _ = _make_reset_budget_windows_job(monkeypatch, key_rows=[], team_rows=[])
    key_batches = iter(
        (
            [
                {"token": "key-1", "budget_limits": []},
                {"token": "key-2", "budget_limits": []},
            ],
            [{"token": "key-3", "budget_limits": []}],
        )
    )

    async def fake_query_raw(query: str, *args):
        if '"LiteLLM_VerificationToken"' in query:
            return next(key_batches)
        if '"LiteLLM_TeamTable"' in query:
            return []
        raise AssertionError(query)

    prisma_client.db.query_raw = AsyncMock(side_effect=fake_query_raw)

    asyncio.run(job.reset_budget_windows())

    key_calls = [
        call for call in prisma_client.db.query_raw.await_args_list if '"LiteLLM_VerificationToken"' in call.args[0]
    ]
    assert len(key_calls) == 2
    assert "token > $1" in key_calls[0].args[0]
    assert "ORDER BY token LIMIT $2" in key_calls[0].args[0]
    assert key_calls[0].args[1:] == ("", 2)
    assert "token > $1" in key_calls[1].args[0]
    assert "ORDER BY token LIMIT $2" in key_calls[1].args[0]
    assert key_calls[1].args[1:] == ("key-2", 2)


def test_reset_budget_windows_paginates_team_rows_with_raw_sql(monkeypatch):
    monkeypatch.setattr(reset_budget_job_module, "RESET_BUDGET_JOB_BATCH_SIZE", 2)
    job, prisma_client, _ = _make_reset_budget_windows_job(monkeypatch, key_rows=[], team_rows=[])
    team_batches = iter(
        (
            [
                {"team_id": "team-1", "budget_limits": []},
                {"team_id": "team-2", "budget_limits": []},
            ],
            [{"team_id": "team-3", "budget_limits": []}],
        )
    )

    async def fake_query_raw(query: str, *args):
        if '"LiteLLM_VerificationToken"' in query:
            return []
        if '"LiteLLM_TeamTable"' in query:
            return next(team_batches)
        raise AssertionError(query)

    prisma_client.db.query_raw = AsyncMock(side_effect=fake_query_raw)

    asyncio.run(job.reset_budget_windows())

    team_calls = [call for call in prisma_client.db.query_raw.await_args_list if '"LiteLLM_TeamTable"' in call.args[0]]
    assert len(team_calls) == 2
    assert "team_id > $1" in team_calls[0].args[0]
    assert "ORDER BY team_id LIMIT $2" in team_calls[0].args[0]
    assert team_calls[0].args[1:] == ("", 2)
    assert "team_id > $1" in team_calls[1].args[0]
    assert "ORDER BY team_id LIMIT $2" in team_calls[1].args[0]
    assert team_calls[1].args[1:] == ("team-2", 2)
