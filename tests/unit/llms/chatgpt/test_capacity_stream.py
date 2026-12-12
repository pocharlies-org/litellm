import asyncio
import json
from pathlib import Path
from typing import Final
from unittest.mock import MagicMock

import pytest

from litellm.llms.chatgpt.capacity_stream import CodexCapacityResponsesWebSocketHandler
from litellm.responses.streaming_iterator import ResponsesWsTurnAdmission

_TURN_SECONDS: Final = 0.05


class _DisconnectingSocket:
    async def receive_text(self) -> str:
        raise RuntimeError("WebSocket is not connected")

    async def send_text(self, data: str) -> None:
        raise AssertionError(f"unexpected frame {data}")


class _RecordingHandler(CodexCapacityResponsesWebSocketHandler):
    outcome: str = "not started"

    async def _process_response_create(
        self, raw_message: str, turn_admission: ResponsesWsTurnAdmission | None = None
    ) -> None:
        try:
            await asyncio.sleep(_TURN_SECONDS)
        except asyncio.CancelledError:
            self.outcome = "cancelled"
            raise
        self.outcome = "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "enabled", "outcome"),
    [
        ("chatgpt/gpt-5.5", "true", "cancelled"),
        ("chatgpt/gpt-5.5", "false", "completed"),
        ("openai/gpt-5.5", "true", "completed"),
    ],
    ids=["chatgpt-capacity-retry", "chatgpt-without-retry", "other-provider"],
)
async def test_only_chatgpt_with_capacity_retry_cancels_a_turn_when_the_client_disconnects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str, enabled: str, outcome: str
) -> None:
    (tmp_path / "auth.json").write_text(
        json.dumps({"access_token": "codex-test-token", "account_id": "codex-test-account", "expires_at": 4102444800})
    )
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(tmp_path))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    monkeypatch.setenv("LITELLM_CODEX_CAPACITY_RETRY_ENABLED", enabled)
    handler: Final = _RecordingHandler(
        websocket=_DisconnectingSocket(),
        model=model,
        logging_obj=MagicMock(),
        first_message=json.dumps({"type": "response.create", "model": model, "input": "hello"}),
    )

    assert await handler.run() is None
    assert handler.outcome == outcome
