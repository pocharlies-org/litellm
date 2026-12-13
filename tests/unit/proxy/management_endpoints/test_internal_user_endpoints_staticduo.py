from typing import Final
from unittest.mock import AsyncMock

import pytest
from pytest_mock import MockerFixture

from litellm.proxy._types import (
    LitellmUserRoles,
    NewUserRequest,
    UserAPIKeyAuth,
)
from litellm.proxy.management_endpoints.internal_user_endpoints import (
    new_user,
)


@pytest.mark.asyncio
async def test_new_user_forwards_default_team_and_nullable_creation_fields(mocker: MockerFixture) -> None:
    prisma: Final = mocker.MagicMock()
    prisma.db.litellm_usertable.count = mocker.AsyncMock(return_value=0)
    mocker.patch("litellm.proxy.proxy_server.prisma_client", prisma)
    mocker.patch("litellm.default_internal_user_params", {"team_id": "default-team", "models": ["default-model"]})
    owner: Final = "litellm.proxy.management_endpoints.internal_user_endpoints"
    mocker.patch(f"{owner}._check_duplicate_user_id", new_callable=AsyncMock)
    mocker.patch(f"{owner}._check_duplicate_user_email", new_callable=AsyncMock)
    generate: Final = mocker.patch(
        f"{owner}.generate_key_helper_fn",
        new=AsyncMock(return_value={"user_id": "new-user", "token": "sk-test", "expires": None}),
    )
    add_member: Final = mocker.patch(f"{owner}._add_user_to_team", new_callable=AsyncMock)
    mocker.patch(f"{owner}._fetch_user_team_ids", new=AsyncMock(return_value=("default-team",)))

    result: Final = await new_user(
        data=NewUserRequest.model_validate(
            {"user_id": "new-user", "auto_create_key": False, "aliases": None, "config": {1: True}, "spend": None}
        ),
        user_api_key_dict=UserAPIKeyAuth(user_id="admin", user_role=LitellmUserRoles.PROXY_ADMIN),
    )

    forwarded: Final = generate.call_args.kwargs
    assert forwarded["table_name"] == "user"
    assert forwarded["team_id"] == "default-team"
    assert forwarded["models"] == ["default-model"]
    assert forwarded["aliases"] is None
    assert forwarded["config"] == {1: True}
    assert forwarded["spend"] is None
    assert add_member.call_args.kwargs["team_id"] == "default-team"
    assert result.teams == ["default-team"]
