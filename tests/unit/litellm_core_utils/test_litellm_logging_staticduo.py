import asyncio
import datetime
import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

import pytest
from pydantic import TypeAdapter

import litellm
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.litellm_logging import Logging as LitellmLogging
from litellm.types.utils import (
    CostBreakdown,
    ModelResponse,
    Usage,
)


@pytest.fixture
def logging_obj() -> LitellmLogging:
    return LitellmLogging(
        model="bedrock/claude-haiku-4-5-20251001-v1:0",
        messages=[{"role": "user", "content": "Hey"}],
        stream=True,
        call_type="completion",
        start_time=time.time(),
        litellm_call_id="12345",
        function_id="1245",
    )


_LITELLM_PARAMS_RECORD: Final = TypeAdapter(dict[str, object])


class _ProviderLogs(CustomLogger):
    def __init__(self) -> None:
        super().__init__()
        self.logged: Final[asyncio.Queue[Mapping[str, object]]] = asyncio.Queue()

    async def async_log_success_event(
        self,
        kwargs: dict[str, object],  # mutable-ok: overrides the CustomLogger hook signature
        response_obj: object,
        start_time: object,
        end_time: object,
    ) -> None:
        self.logged.put_nowait(kwargs)

    async def async_log_failure_event(
        self,
        kwargs: dict[str, object],  # mutable-ok: overrides the CustomLogger hook signature
        response_obj: object,
        start_time: object,
        end_time: object,
    ) -> None:
        self.logged.put_nowait(kwargs)

    async def next_providers(self) -> tuple[object, object]:
        logged: Final = await asyncio.wait_for(self.logged.get(), timeout=10)
        return _providers_in(logged)


def _providers_in(logged: Mapping[str, object]) -> tuple[object, object]:
    params: Final = _LITELLM_PARAMS_RECORD.validate_python(logged["litellm_params"])
    return logged.get("custom_llm_provider"), params.get("custom_llm_provider")


@pytest.fixture
def provider_logs(monkeypatch: pytest.MonkeyPatch) -> _ProviderLogs:
    logs: Final = _ProviderLogs()
    monkeypatch.setattr(litellm, "disable_aiohttp_transport", True)
    monkeypatch.setattr(litellm, "callbacks", [logs])
    monkeypatch.setattr(litellm, "_async_success_callback", [logs])
    monkeypatch.setattr(litellm, "_async_failure_callback", [logs])
    litellm.in_memory_llm_clients_cache.flush_cache()
    return logs


def _logged_providers(logging_obj: LitellmLogging) -> tuple[object, object]:
    logged: Final[Mapping[str, object]] = logging_obj.model_call_details
    return _providers_in(logged)


_PUBLISHED_LONG_CONTEXT_MODEL: Final = "lit-published-long-context-tier-model"


_PUBLISHED_LONG_CONTEXT_DEPLOYMENT: Final = f"openai/{_PUBLISHED_LONG_CONTEXT_MODEL}"


_PUBLISHED_LONG_CONTEXT_RATES: Final = MappingProxyType(
    {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 2e-6,
        "output_cost_per_token": 8e-6,
        "input_cost_per_token_above_200k_tokens": 4e-6,
        "output_cost_per_token_above_200k_tokens": 16e-6,
    }
)


@pytest.fixture
def _published_long_context_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(litellm, "model_cost", litellm.get_model_cost_map(url=""))
    litellm.register_model(
        model_cost={_PUBLISHED_LONG_CONTEXT_MODEL: dict(_PUBLISHED_LONG_CONTEXT_RATES)}, persist_across_reloads=False
    )


def test_tier_only_deployment_pricing_uses_published_flat_rate_for_short_usage(
    _published_long_context_model: None,
) -> None:
    from litellm import Router
    from litellm.cost_calculator import completion_cost
    from litellm.litellm_core_utils.litellm_logging import deployment_pricing_model_info

    deployment_id: Final = Router(
        model_list=[
            {
                "model_name": "long-context-override",
                "litellm_params": {"model": _PUBLISHED_LONG_CONTEXT_DEPLOYMENT, "api_key": "sk-test"},
                "model_info": {
                    "id": "long-context-tier-only-deployment",
                    "input_cost_per_token_above_200k_tokens": 1e-3,
                    "output_cost_per_token_above_200k_tokens": 2e-3,
                },
            }
        ]
    ).model_list[0]["model_info"]["id"]
    info: Final = deployment_pricing_model_info(deployment_id, _PUBLISHED_LONG_CONTEXT_DEPLOYMENT)
    assert info is not None
    assert info["input_cost_per_token"] == _PUBLISHED_LONG_CONTEXT_RATES["input_cost_per_token"]
    assert info["output_cost_per_token"] == _PUBLISHED_LONG_CONTEXT_RATES["output_cost_per_token"]
    assert info["input_cost_per_token_above_200k_tokens"] == 1e-3
    assert info["output_cost_per_token_above_200k_tokens"] == 2e-3

    from litellm.types.utils import ModelResponse, Usage

    short: Final = ModelResponse(
        model=_PUBLISHED_LONG_CONTEXT_DEPLOYMENT,
        usage=Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
    )
    assert completion_cost(
        model=_PUBLISHED_LONG_CONTEXT_DEPLOYMENT,
        completion_response=short,
        custom_llm_provider="openai",
        custom_pricing=True,
        router_model_id=deployment_id,
        requested_model_info_override=info,
    ) == pytest.approx(100 * 2e-6 + 20 * 8e-6)


def test_tier_only_deployment_pricing_override_isolated_to_that_deployment(
    _published_long_context_model: None,
) -> None:
    from litellm import Router
    from litellm.cost_calculator import completion_cost
    from litellm.litellm_core_utils.litellm_logging import deployment_pricing_model_info
    from litellm.types.utils import ModelResponse, Usage

    router: Final = Router(
        model_list=[
            {
                "model_name": "long-context-override",
                "litellm_params": {"model": _PUBLISHED_LONG_CONTEXT_DEPLOYMENT, "api_key": "sk-test"},
                "model_info": {
                    "id": "long-context-tier-only-isolated",
                    "input_cost_per_token_above_200k_tokens": 1e-3,
                    "output_cost_per_token_above_200k_tokens": 2e-3,
                },
            },
            {
                "model_name": "long-context-sibling",
                "litellm_params": {"model": _PUBLISHED_LONG_CONTEXT_DEPLOYMENT, "api_key": "sk-test"},
                "model_info": {"id": "long-context-tier-only-sibling"},
            },
        ]
    )
    override_id: Final = router.model_list[0]["model_info"]["id"]
    sibling_id: Final = router.model_list[1]["model_info"]["id"]
    override_info: Final = deployment_pricing_model_info(override_id, _PUBLISHED_LONG_CONTEXT_DEPLOYMENT)
    sibling_info: Final = deployment_pricing_model_info(sibling_id, _PUBLISHED_LONG_CONTEXT_DEPLOYMENT)
    assert override_info is not None and sibling_info is None

    response: Final = ModelResponse(
        model=_PUBLISHED_LONG_CONTEXT_DEPLOYMENT,
        usage=Usage(prompt_tokens=300_000, completion_tokens=20, total_tokens=300_020),
    )
    override_cost: Final = completion_cost(
        model=_PUBLISHED_LONG_CONTEXT_DEPLOYMENT,
        completion_response=response,
        custom_llm_provider="openai",
        custom_pricing=True,
        router_model_id=override_id,
        requested_model_info_override=override_info,
    )
    sibling_cost: Final = completion_cost(
        model=_PUBLISHED_LONG_CONTEXT_DEPLOYMENT,
        completion_response=response,
        custom_llm_provider="openai",
        custom_pricing=False,
    )
    assert override_cost == pytest.approx(300_000 * 1e-3 + 20 * 2e-3)
    assert sibling_cost == pytest.approx(300_000 * 4e-6 + 20 * 16e-6)
    assert sibling_cost < override_cost
    assert litellm.model_cost[_PUBLISHED_LONG_CONTEXT_MODEL]["input_cost_per_token_above_200k_tokens"] == 4e-6


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False], ids=["priced_batch", "hidden_cost_only"])
async def test_batch_callbacks_keep_the_aggregate_price_with_a_custom_priced_deployment(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    from litellm.types.utils import LiteLLMBatch

    class CostRecorder(CustomLogger):
        def __init__(self) -> None:
            super().__init__()
            self.payloads: tuple[Mapping[str, object], ...] = ()

        async def async_log_success_event(
            self, kwargs: Mapping[str, object], response_obj: object, start_time: object, end_time: object
        ) -> None:
            payload: Final = TypeAdapter(Mapping[str, object]).validate_python(kwargs["standard_logging_object"])
            self.payloads = (*self.payloads, payload)

    recorder: Final = CostRecorder()
    deployment: Final = "batch-callback-custom-rates"
    monkeypatch.setitem(
        litellm.model_cost,
        deployment,
        {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002, "litellm_provider": "openai"},
    )
    monkeypatch.setattr(litellm, "_async_success_callback", [])
    monkeypatch.setattr(litellm, "success_callback", [])
    logging_obj: Final = LitellmLogging(
        model="gpt-4o-mini",
        messages=[],
        stream=False,
        call_type="aretrieve_batch",
        start_time=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc),
        litellm_call_id="batch-priced-callback",
        function_id="batch-priced-callback",
        dynamic_async_success_callbacks=[recorder],
    )
    logging_obj.update_environment_variables(
        litellm_params={"metadata": {"model_info": {"id": deployment}, "response_cost": 8.0}},
        optional_params={},
        custom_llm_provider="openai",
    )
    batch: Final = LiteLLMBatch(
        id="batch_priced",
        completion_window="24h",
        created_at=1,
        endpoint="/v1/chat/completions",
        input_file_id="file-in",
        status="completed" if complete else "in_progress",
        output_file_id="file-out" if complete else None,
    )
    batch.hidden_params = {"response_cost": 9.0}

    await logging_obj.async_success_handler(
        result=batch,
        batch_cost=0.1 if complete else None,
        batch_usage=Usage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        batch_models=["gpt-4o-mini"],
        batch_prompt_cost=0.05,
        batch_completion_cost=0.05,
    )

    (payload,) = recorder.payloads
    assert payload["response_cost"] == (0.1 if complete else 0.0)
    breakdown: Final = TypeAdapter(CostBreakdown | None).validate_python(payload["cost_breakdown"])
    costs: Final = (
        None if breakdown is None else (breakdown["input_cost"], breakdown["output_cost"], breakdown["total_cost"])
    )
    assert costs == ((0.05, 0.05, 0.1) if complete else None)


async def test_late_attempt_failure_keeps_the_retry_provider(
    logging_obj: LitellmLogging, provider_logs: _ProviderLogs
) -> None:
    logging_obj.update_environment_variables(litellm_params={}, optional_params={}, custom_llm_provider="openai")
    report_failure: Final = logging_obj.dispatch_attempt_failure_handlers(ValueError("upstream failed"), "trace")
    logging_obj.model_call_details["custom_llm_provider"] = "cohere"

    await logging_obj.async_success_handler(ModelResponse())
    await report_failure

    assert await provider_logs.next_providers() == ("cohere", "cohere")
    assert await provider_logs.next_providers() == ("openai", "openai")
    assert _logged_providers(logging_obj) == ("cohere", "cohere")
