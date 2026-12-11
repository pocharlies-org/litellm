from typing import Final

import pytest

from litellm.proxy.db import baseline_accounting
from litellm.proxy.db.baseline_accounting import (
    BaselinePublication,
    DailyBaselineAttribution,
    DailyBaselineTarget,
)


class _RecordingDatabase:
    def __init__(self) -> None:
        self.statements: list[
            tuple[str, tuple[object, ...]]
        ] = []  # mutable-ok: a test double that records what was executed

    async def execute_raw(self, statement: str, *values: object) -> int:
        self.statements.append((statement, values))
        return 1


def _team_savings_change() -> baseline_accounting._Change:
    return baseline_accounting._Change(
        request_id="request-1",
        publication=BaselinePublication(
            comparison_id="comparison-1", comparison_started_at=1.0, status="unknown", reason="test"
        ),
        api_key="hashed-key",
        session_id="session-1",
        router_name="router",
        baseline_model="baseline",
        covered_delta=1,
        actual_delta=1.0,
        savings_delta=0.5,
        daily=DailyBaselineAttribution(
            date="2026-12-01",
            api_key="hashed-key",
            targets=(DailyBaselineTarget(entity="team", entity_id="team-1"),),
        ),
    )


@pytest.mark.asyncio
async def test_team_savings_adjustment_writes_the_current_empty_dimension_row():
    db: Final = _RecordingDatabase()

    await baseline_accounting._publish(db, (_team_savings_change(),))

    ((team_upsert, values),) = tuple(entry for entry in db.statements if '"LiteLLM_DailyTeamSpend"' in entry[0])
    assert values[1:4] == ("team-1", "", "")
    assert (
        'ON CONFLICT ("team_id", "user_id", "ai_tool", "date", "api_key", "model", '
        '"custom_llm_provider", "mcp_namespaced_tool_name", "endpoint")'
    ) in team_upsert
