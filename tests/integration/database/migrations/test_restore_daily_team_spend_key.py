"""Daily team spend survives delayed migrations and remains writable on the nine-column key."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Final
from uuid import uuid4

import psycopg
import pytest
from litellm_proxy_extras.destructive_migrations import shipped_destructive_migrations
from psycopg import sql

from litellm.proxy.db.daily_spend_bulk_upsert import DAILY_SPEND_TABLES, build_bulk_upsert, merge_by_conflict_key

_DESTRUCTIVE_DIR: Final = Path(__file__).parents[4] / (
    "litellm/proxy-extras/litellm_proxy_extras/destructive_migrations"
)
_SUMMED: Final = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "compression_saved_tokens",
    "compression_savings_spend",
    "prompt_caching_savings_spend",
    "gateway_injected_caching_savings_spend",
    "autorouter_savings_spend",
    "guardrail_spend",
    "customer_margin_spend",
    "spend",
    "api_requests",
    "successful_requests",
    "failed_requests",
    "total_response_time_ms",
    "timed_requests",
    "ptu_flat_cost",
)
_TABLE: Final = sql.SQL(
    """
    CREATE TABLE "LiteLLM_DailyTeamSpend" (
        "id" TEXT PRIMARY KEY,
        "team_id" TEXT, "date" TEXT NOT NULL, "api_key" TEXT NOT NULL, "model" TEXT, "model_group" TEXT,
        "custom_llm_provider" TEXT, "mcp_namespaced_tool_name" TEXT, "endpoint" TEXT,
        "user_id" TEXT NOT NULL DEFAULT '', "ai_tool" TEXT NOT NULL DEFAULT '',
        {summed},
        "created_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
        "updated_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """
).format(
    summed=sql.SQL(", ").join(
        sql.SQL("{} DOUBLE PRECISION NOT NULL DEFAULT 0").format(sql.Identifier(column)) for column in _SUMMED
    )
)
_NINE_COLUMN_KEY: Final = """
    CREATE UNIQUE INDEX "LiteLLM_DailyTeamSpend_dimensions_key" ON "LiteLLM_DailyTeamSpend"(
        "team_id", "date", "api_key", "model", "custom_llm_provider", "mcp_namespaced_tool_name", "endpoint",
        "user_id", "ai_tool"
    )
"""
_INSERT: Final = sql.SQL(
    'INSERT INTO "LiteLLM_DailyTeamSpend" '
    '("id", "team_id", "date", "api_key", "model", "custom_llm_provider", "mcp_namespaced_tool_name", "endpoint",'
    " \"user_id\", \"ai_tool\", {summed}) VALUES (%s, %s, '2026-12-01', 'key', 'gpt', 'openai', '', '/chat',"
    " %s, %s, {values})"
).format(
    summed=sql.SQL(", ").join(sql.Identifier(column) for column in _SUMMED),
    values=sql.SQL(", ").join(sql.Placeholder() for _ in _SUMMED),
)
_TOTALS: Final = sql.SQL('SELECT {} FROM "LiteLLM_DailyTeamSpend"').format(
    sql.SQL(", ").join(sql.SQL("SUM({})").format(sql.Identifier(column)) for column in _SUMMED)
)
_ROWS: Final = (
    ("split-plain", "team-split", "", ""),
    ("split-user", "team-split", "user-1", ""),
    ("split-tool", "team-split", "user-1", "claude-code"),
    ("lone-plain", "team-plain", "", ""),
    ("lone-user", "team-user", "user-2", "cursor"),
)


@pytest.fixture
def connection() -> Iterator[psycopg.Connection[tuple[object, ...]]]:
    schema: Final = f"team_spend_key_{uuid4().hex}"
    with psycopg.connect(os.environ["DATABASE_URL"].split("?")[0], autocommit=True) as opened:
        opened.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        opened.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        try:
            opened.execute(_TABLE)
            yield opened
        finally:
            opened.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _run_migrations(connection: psycopg.Connection[tuple[object, ...]]) -> None:
    for _, statements in shipped_destructive_migrations(_DESTRUCTIVE_DIR):
        with connection.transaction():
            for statement in statements:
                connection.execute(statement.encode())


def _unique_indexes(connection: psycopg.Connection[tuple[object, ...]]) -> set[object]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
            " AND tablename = 'LiteLLM_DailyTeamSpend' AND indexdef LIKE 'CREATE UNIQUE%%' AND indexname NOT LIKE '%%pkey'"
        ).fetchall()
    }


def test_delayed_migrations_preserve_every_historical_dimension_and_allow_new_spend(
    connection: psycopg.Connection[tuple[object, ...]],
) -> None:
    connection.execute(_NINE_COLUMN_KEY)
    for position, (row_id, team_id, user_id, ai_tool) in enumerate(_ROWS, start=1):
        connection.execute(
            _INSERT,
            (row_id, team_id, user_id, ai_tool, *(position * (offset + 1) for offset in range(len(_SUMMED)))),
        )
    rows_before: Final = connection.execute('SELECT * FROM "LiteLLM_DailyTeamSpend" ORDER BY id').fetchall()
    totals_before: Final = connection.execute(_TOTALS).fetchone()

    _run_migrations(connection)
    _run_migrations(connection)

    assert connection.execute('SELECT * FROM "LiteLLM_DailyTeamSpend" ORDER BY id').fetchall() == rows_before
    assert connection.execute(_TOTALS).fetchone() == totals_before
    assert _unique_indexes(connection) == {"LiteLLM_DailyTeamSpend_dimensions_key"}

    table: Final = DAILY_SPEND_TABLES["team"]
    base: Final = {
        "team_id": "team-split",
        "date": "2026-12-01",
        "api_key": "key",
        "model": "gpt",
        "custom_llm_provider": "openai",
        "mcp_namespaced_tool_name": "",
        "endpoint": "/chat",
    }
    transactions: Final = (
        {**base, "spend": 0.25, "api_requests": 1},
        {**base, "user_id": "user-1", "ai_tool": "claude-code", "spend": 0.5, "api_requests": 2},
    )
    statement, values = build_bulk_upsert(table, merge_by_conflict_key(table, transactions))
    with psycopg.RawCursor(connection) as cursor:
        cursor.execute(statement, values)
        cursor.execute(statement, values)

    assert connection.execute(
        'SELECT id, user_id, ai_tool, spend, api_requests FROM "LiteLLM_DailyTeamSpend" WHERE team_id = %s ORDER BY id',
        ("team-split",),
    ).fetchall() == [
        ("split-plain", "", "", _SUMMED.index("spend") + 1 + 0.5, _SUMMED.index("api_requests") + 1 + 2),
        (
            "split-tool",
            "user-1",
            "claude-code",
            3 * (_SUMMED.index("spend") + 1) + 1.0,
            3 * (_SUMMED.index("api_requests") + 1) + 4,
        ),
        ("split-user", "user-1", "", 2 * (_SUMMED.index("spend") + 1), 2 * (_SUMMED.index("api_requests") + 1)),
    ]
