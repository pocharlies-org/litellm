import pytest
from fastapi import HTTPException

import litellm
from litellm.caching.caching import DualCache
from litellm.proxy.utils import create_model_info_response


def test_create_model_info_response_resolves_alias_to_deployment_model():
    """A public model name that is not itself a cost-map key must not be resolved through
    the fallback-generalization rules: `bedrock-claude-opus-5` matches the generic
    claude-family baseline (200k/64k) by substring, while the deployment it fronts really
    accepts 1M/128k. Regression for the /v1/models alias resolution introduced in v1.94.0."""
    from litellm import Router

    saved_model_cost = dict(litellm.model_cost)
    try:
        router = Router(
            model_list=[
                {
                    "model_name": "bedrock-claude-opus-5",
                    "litellm_params": {
                        "custom_llm_provider": "bedrock",
                        "model": "bedrock/eu.anthropic.claude-opus-5",
                    },
                    "model_info": {"base_model": "eu.anthropic.claude-opus-5"},
                }
            ]
        )

        response = create_model_info_response(model_id="bedrock-claude-opus-5", provider="openai", llm_router=router)
    finally:
        litellm.model_cost.clear()
        litellm.model_cost.update(saved_model_cost)

    assert response["max_input_tokens"] == 1000000
    assert response["max_output_tokens"] == 128000


def test_create_model_info_response_keeps_exact_alias_over_generalized_deployment_model():
    """Mirror of the alias bug: when the deployment points at a custom backend name that
    only matches a generalization rule, the listed name's exact cost-map entry is the
    better answer and must win."""
    from litellm import Router

    saved_model_cost = dict(litellm.model_cost)
    try:
        router = Router(
            model_list=[
                {
                    "model_name": "claude-opus-5",
                    "litellm_params": {
                        "custom_llm_provider": "bedrock",
                        "model": "bedrock/my-claude-opus-5-provisioned",
                    },
                }
            ]
        )

        response = create_model_info_response(model_id="claude-opus-5", provider="openai", llm_router=router)
    finally:
        litellm.model_cost.clear()
        litellm.model_cost.update(saved_model_cost)

    assert response["max_input_tokens"] == 1000000


def test_create_model_info_response_falls_back_to_alias_for_opaque_deployment_name():
    """An Azure deployment named after the resource rather than the model has no cost-map
    entry; the listed name still does, and must keep answering."""
    from litellm import Router

    saved_model_cost = dict(litellm.model_cost)
    try:
        router = Router(
            model_list=[
                {
                    "model_name": "gpt-4o",
                    "litellm_params": {"model": "azure/my-gpt4o-deployment"},
                }
            ]
        )

        response = create_model_info_response(model_id="gpt-4o", provider="openai", llm_router=router)
    finally:
        litellm.model_cost.clear()
        litellm.model_cost.update(saved_model_cost)

    assert response["max_input_tokens"] == 128000
    assert response["max_output_tokens"] == 16384


@pytest.mark.asyncio
@pytest.mark.parametrize("limiter_version", [1, 3])
@pytest.mark.parametrize("limit", ["rpm_limit", "max_parallel_requests"])
async def test_internal_realtime_observer_preserves_quota_and_custom_hooks(monkeypatch, limiter_version, limit):
    import asyncio
    from datetime import datetime

    from litellm.caching.caching import DualCache
    from litellm.integrations.custom_logger import CustomLogger
    from litellm.integrations.custom_logger_v2 import CustomLoggerV2, on
    from litellm.integrations.custom_logger_v2 import Hook as V2Hook
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.common_utils.user_api_key_cache import UserApiKeyCache
    from litellm.proxy.hooks.parallel_request_limiter import _PROXY_MaxParallelRequestsHandler
    from litellm.proxy.hooks.parallel_request_limiter_v3 import (
        _PROXY_MaxParallelRequestsHandler_v3,
        _request_stash,
        get_request_stash,
    )
    from litellm.proxy.hooks.parallel_request_limiter_v3_native import native_parallel_request_limiter
    from litellm.proxy.utils import InternalUsageCache, ProxyLogging

    observed = []
    observed_v2 = []

    class Hook(CustomLogger):
        async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
            observed.append(call_type)
            return {**data, "extra_headers": {"x-hook": "required"}}

    class V2Observer(CustomLoggerV2):
        @on(V2Hook.pre_call, awaited=True)
        async def record(self, view, ctx):
            observed_v2.append(ctx.call.kind.call_type)

    cache = DualCache()
    limiter_type = _PROXY_MaxParallelRequestsHandler if limiter_version == 1 else _PROXY_MaxParallelRequestsHandler_v3
    limiter = limiter_type(InternalUsageCache(dual_cache=cache))
    proxy = ProxyLogging(UserApiKeyCache())
    callbacks = [limiter, Hook(), V2Observer()]
    if isinstance(limiter, _PROXY_MaxParallelRequestsHandler_v3):
        callbacks = [native_parallel_request_limiter(limiter), *callbacks]
    monkeypatch.setattr(litellm, "callbacks", callbacks)
    token = _request_stash.set(None)
    try:
        auth = UserAPIKeyAuth(api_key="observer-quota-test", **{limit: 1})
        await proxy.pre_call_hook(
            auth, {"model": "voice", "litellm_call_id": "signaling", "metadata": {}}, "arealtime_calls"
        )
        await asyncio.sleep(0)
        initial_stash = get_request_stash()
        result = await proxy.pre_call_hook(
            auth,
            {"model": "voice", "litellm_call_id": "observer", "metadata": {}},
            "_arealtime",
            internal_realtime_observer=True,
        )
        assert result["extra_headers"] == {"x-hook": "required"}
        assert observed == ["arealtime_calls", "_arealtime"]
        assert observed_v2 == observed
        if limiter_version == 3:
            assert initial_stash is not None
            assert get_request_stash() is initial_stash
            assert initial_stash.owner_litellm_call_id == "signaling"
        if limit == "max_parallel_requests":
            await limiter.async_log_success_event(
                {
                    "litellm_call_id": "signaling",
                    "litellm_params": {"metadata": {"user_api_key": auth.api_key, "user_api_key_model_max_budget": {}}},
                },
                litellm.ModelResponse(usage=litellm.Usage(total_tokens=0)),
                datetime.now(),
                datetime.now(),
            )
            if limiter_version == 3:
                assert initial_stash.parallel_slot is None
            await proxy.pre_call_hook(
                auth, {"model": "voice", "litellm_call_id": "next", "metadata": {}}, "arealtime_calls"
            )
        if limiter_version == 1 and limit == "max_parallel_requests":
            from litellm.proxy._types import InternalRequestOrigin

            await asyncio.sleep(0)
            observer_kwargs = {
                "internal_request_origin": InternalRequestOrigin.REALTIME_OBSERVER,
                "litellm_call_id": "observer",
                "litellm_params": {"metadata": {"user_api_key": auth.api_key, "user_api_key_model_max_budget": {}}},
            }
            await limiter.async_log_success_event(
                observer_kwargs,
                litellm.ModelResponse(usage=litellm.Usage(total_tokens=17)),
                datetime.now(),
                datetime.now(),
            )
            current = await limiter.internal_usage_cache.async_get_cache(
                key=f"{auth.api_key}::{datetime.now():%Y-%m-%d-%H-%M}::request_count", litellm_parent_otel_span=None
            )
            assert current["current_requests"] == 1
            assert current["current_tpm"] == 17
        with pytest.raises(HTTPException) as error:
            await proxy.pre_call_hook(
                auth,
                {"model": "voice", "litellm_call_id": "forged", "metadata": {}, "internal_realtime_observer": True},
                "_arealtime",
            )
        assert error.value.status_code == 429
    finally:
        _request_stash.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["key", "user", "team", "end_user"])
async def test_internal_observer_missing_legacy_counter_only_adds_usage(scope):
    from datetime import datetime

    from litellm.proxy._types import InternalRequestOrigin
    from litellm.proxy.hooks.parallel_request_limiter import _PROXY_MaxParallelRequestsHandler
    from litellm.proxy.utils import InternalUsageCache

    limiter = _PROXY_MaxParallelRequestsHandler(InternalUsageCache(dual_cache=DualCache()))
    metadata = {"user_api_key": "expired-key", "user_api_key_model_max_budget": {}}
    if scope in ("user", "team"):
        metadata[f"user_api_key_{scope}_id"] = "expired-scope"
    kwargs = {
        "internal_request_origin": InternalRequestOrigin.REALTIME_OBSERVER,
        "litellm_params": {"metadata": metadata},
        **({"user": "expired-scope"} if scope == "end_user" else {}),
    }
    await limiter.async_log_success_event(
        kwargs, litellm.ModelResponse(usage=litellm.Usage(total_tokens=23)), datetime.now(), datetime.now()
    )
    identity = "expired-key" if scope == "key" else "expired-scope"
    current = await limiter.internal_usage_cache.async_get_cache(
        key=f"{identity}::{datetime.now():%Y-%m-%d-%H-%M}::request_count", litellm_parent_otel_span=None
    )
    assert current == {"current_requests": 0, "current_tpm": 23, "current_rpm": 0}
