import os
import uuid
from typing import Final

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from litellm.models.mcp_policy import PolicyFingerprint
from litellm.repositories.mcp_policy_repository import _FINGERPRINT_SQL

_POLICY_TABLES: Final = """
CREATE TABLE "LiteLLM_VerificationToken" (
    token text, user_id text, team_id text, organization_id text, object_permission_id text,
    access_group_ids text[], budget_id text, project_id text, spend int
);
CREATE TABLE "LiteLLM_UserTable" (user_id text, teams text[], organization_id text, object_permission_id text);
CREATE TABLE "LiteLLM_TeamTable" (team_id text, organization_id text, object_permission_id text, access_group_ids text[]);
CREATE TABLE "LiteLLM_OrganizationTable" (organization_id text, object_permission_id text, budget_id text);
CREATE TABLE "LiteLLM_TeamMembership" (user_id text, team_id text, budget_id text);
CREATE TABLE "LiteLLM_OrganizationMembership" (user_id text, organization_id text, budget_id text);
CREATE TABLE "LiteLLM_ObjectPermissionTable" (object_permission_id text, mcp_toolsets text[], mcp_servers text[]);
CREATE TABLE "LiteLLM_AccessGroupTable" (access_group_id text);
CREATE TABLE "LiteLLM_BudgetTable" (budget_id text);
INSERT INTO "LiteLLM_VerificationToken" (token, user_id, object_permission_id, spend)
VALUES ('fixture-key', 'fixture-user', 'fixture-permission', 0);
INSERT INTO "LiteLLM_ObjectPermissionTable" VALUES ('fixture-permission', '{}', '{fixture-server}');
"""


def _read_fingerprint(connection: psycopg.Connection[tuple[object, ...]]) -> PolicyFingerprint:
    with psycopg.RawCursor(connection, row_factory=dict_row) as cursor:
        cursor.execute(_FINGERPRINT_SQL, ("fixture-key", None, None, None))
        return PolicyFingerprint.model_validate(cursor.fetchone())


def test_mcp_policy_fingerprint_runs_without_postgres_md5() -> None:
    schema: Final = sql.Identifier(f"mcp_policy_{uuid.uuid4().hex}")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as connection:
        with connection.transaction(force_rollback=True):
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            connection.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(schema))
            connection.execute(_POLICY_TABLES)
            connection.execute(
                """
                CREATE FUNCTION md5(text) RETURNS text LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'MD5 is unavailable for this test' USING ERRCODE = 'XX000';
                END
                $$
                """
            )
            # The savepoint proves this session rejects MD5 while keeping the fixture transaction usable.
            with pytest.raises(psycopg.errors.InternalError, match="MD5 is unavailable"), connection.transaction():
                connection.execute("SELECT md5('fixture'::text)")

            before: Final = _read_fingerprint(connection)
            assert before.key_found
            assert before.reachable.user_id == "fixture-user"
            assert before.reachable.permission_ids == ("fixture-permission",)

            connection.execute('UPDATE "LiteLLM_VerificationToken" SET spend = 10')
            assert _read_fingerprint(connection) == before

            connection.execute("""UPDATE "LiteLLM_ObjectPermissionTable" SET mcp_servers = '{}'""")
            assert _read_fingerprint(connection).digest != before.digest
