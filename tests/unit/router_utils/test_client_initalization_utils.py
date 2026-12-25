import asyncio
from typing import Final

import pytest

import litellm
from litellm import CustomLLM, Router
from litellm.router_api import ChangeSet
from litellm.router_rust.invoke.slots import deployment_slot
from litellm.router_utils.client_initalization_utils import MaxParallelRequestsLimit
from litellm.types.router import Deployment
from litellm.types.utils import ModelResponse


def _limit(max_parallel_requests: int = 1) -> MaxParallelRequestsLimit:
    return MaxParallelRequestsLimit(
        max_parallel_requests=max_parallel_requests, model_id="deployment-1", model_group="gpt-5.6"
    )


async def _hold(limit: MaxParallelRequestsLimit, release: asyncio.Event) -> str:
    async with limit:
        await release.wait()
        return "ok"


@pytest.mark.asyncio
async def test_request_arriving_while_every_slot_is_in_use_waits_for_a_slot():
    limit: Final = _limit(max_parallel_requests=2)
    release: Final = asyncio.Event()
    holders: Final = [asyncio.create_task(_hold(limit, release)) for _ in range(2)]
    await asyncio.sleep(0)
    assert limit.in_flight == 2

    waiting: Final = asyncio.create_task(_hold(limit, release))
    await asyncio.sleep(0)
    assert not waiting.done()
    assert limit.in_flight == 2

    release.set()
    assert await asyncio.wait_for(asyncio.gather(*holders, waiting), timeout=2) == ["ok", "ok", "ok"]
    assert limit.in_flight == 0
    async with limit:
        assert limit.in_flight == 1
    assert limit.in_flight == 0


@pytest.mark.asyncio
async def test_burst_over_the_cap_queues_every_caller_fifo_and_never_exceeds_the_cap():
    limit: Final = _limit(max_parallel_requests=3)
    release: Final = asyncio.Event()
    order: list[int] = []
    active = 0
    peak = 0

    async def attempt(index: int) -> str:
        nonlocal active, peak
        async with limit:
            active += 1
            peak = max(peak, active)
            order.append(index)
            if release.is_set():
                await asyncio.sleep(0)
            else:
                await release.wait()
            active -= 1
        return "ok"

    callers: Final = [asyncio.create_task(attempt(index)) for index in range(10)]
    await asyncio.sleep(0)
    assert limit.in_flight == 3
    assert len(order) == 3
    release.set()
    outcomes: Final = await asyncio.wait_for(asyncio.gather(*callers), timeout=2)
    assert outcomes == ["ok"] * 10
    assert order == list(range(10))
    assert peak == 3
    assert limit.in_flight == 0


@pytest.mark.asyncio
async def test_cancelling_a_waiter_frees_nothing_early_and_lets_the_next_one_through():
    limit: Final = _limit(max_parallel_requests=1)
    gate: Final = asyncio.Event()
    order: list[int] = []

    async def hold(index: int) -> None:
        async with limit:
            order.append(index)
            await gate.wait()

    holder: Final = asyncio.create_task(hold(0))
    cancelled: Final = asyncio.create_task(hold(1))
    following: Final = asyncio.create_task(hold(2))
    await asyncio.sleep(0)
    cancelled.cancel()
    await asyncio.sleep(0)
    assert limit.in_flight == 1
    gate.set()
    await asyncio.wait_for(asyncio.gather(holder, following), timeout=2)
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert order == [0, 2]
    assert limit.in_flight == 0


@pytest.mark.asyncio
async def test_slot_is_released_when_the_held_call_raises():
    limit: Final = _limit()
    with pytest.raises(RuntimeError):
        async with limit:
            raise RuntimeError("provider blew up")
    assert limit.in_flight == 0
    async with limit:
        assert limit.in_flight == 1
    assert limit.in_flight == 0


async def _concurrent_outcomes(router: Router, calls: int) -> list[ModelResponse]:
    return await asyncio.gather(
        *[
            router.acompletion(
                model="gpt-5.6", messages=[{"role": "user", "content": "hi"}], mock_response="ok", mock_delay=0.05
            )
            for _ in range(calls)
        ]
    )


@pytest.mark.parametrize(
    "litellm_params",
    [
        {"max_parallel_requests": 2, "rpm": 7, "tpm": 100_000},
        {"rpm": 7, "tpm": 100_000},
        {"tpm": 100_000},
        {"tpm": 100},
    ],
)
@pytest.mark.asyncio
async def test_router_deployment_queues_past_its_derived_cap(litellm_params: dict[str, int]):
    router: Final = Router(
        model_list=[
            {"model_name": "gpt-5.6", "litellm_params": {"model": "openai/gpt-5.6", "api_key": "k", **litellm_params}}
        ],
        num_retries=0,
    )

    outcomes: Final = await asyncio.wait_for(_concurrent_outcomes(router, 2), timeout=5)

    assert all(outcome.choices[0].message.content == "ok" for outcome in outcomes)


@pytest.mark.asyncio
async def test_router_without_any_concurrency_setting_has_no_limit():
    router: Final = Router(
        model_list=[{"model_name": "gpt-5.6", "litellm_params": {"model": "openai/gpt-5.6", "api_key": "k"}}],
        num_retries=0,
    )

    outcomes: Final = await _concurrent_outcomes(router, 20)

    assert all(outcome.choices[0].message.content == "ok" for outcome in outcomes)


class _GatedProvider(CustomLLM):
    def __init__(self) -> None:
        super().__init__()
        self.active = 0
        self.gate = asyncio.Event()

    async def acompletion(self, *args: object, **kwargs: object) -> ModelResponse:
        self.active += 1
        try:
            await self.gate.wait()
        finally:
            self.active -= 1
        return ModelResponse()


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> _GatedProvider:
    gated: Final = _GatedProvider()
    monkeypatch.setattr(litellm, "custom_provider_map", [{"provider": "gated", "custom_handler": gated}])
    return gated


def _deployment(max_parallel_requests: int | None) -> dict[str, object]:
    return {
        "model_name": "gpt-5.6",
        "litellm_params": {"model": "gated/gpt-5.6", "api_key": "k", "max_parallel_requests": max_parallel_requests},
        "model_info": {"id": "deployment-1"},
    }


def _update(router: Router, max_parallel_requests: int | None) -> None:
    _ = router.apply(ChangeSet(upsert=[Deployment(**_deployment(max_parallel_requests))]))


async def _send(router: Router, calls: int) -> list[asyncio.Task[ModelResponse]]:
    sent: Final = [
        asyncio.create_task(router.acompletion(model="gpt-5.6", messages=[{"role": "user", "content": "hi"}]))
        for _ in range(calls)
    ]
    await asyncio.sleep(0.2)
    return sent


async def _finish(provider: _GatedProvider, sent: list[asyncio.Task[ModelResponse]]) -> None:
    provider.gate.set()
    _ = await asyncio.wait_for(asyncio.gather(*sent), timeout=5)
    provider.gate.clear()


@pytest.mark.asyncio
async def test_updated_max_parallel_requests_applies_to_a_deployment_that_already_served_requests(
    provider: _GatedProvider,
):
    router: Final = Router(model_list=[_deployment(1)], num_retries=0)
    reached_provider: list[int] = []

    for updated_limit in (1, 5, 2, None):
        _update(router, updated_limit)
        sent = await _send(router, 8)
        reached_provider.append(provider.active)
        await _finish(provider, sent)

    assert reached_provider == [1, 5, 2, 8]


@pytest.mark.parametrize(("raised_limit", "expected_active"), [(3, 3), (None, 5)])
@pytest.mark.asyncio
async def test_raising_the_limit_lets_queued_requests_through_on_the_next_arrival(
    provider: _GatedProvider, raised_limit: int | None, expected_active: int
):
    router: Final = Router(model_list=[_deployment(1)], num_retries=0)
    queued: Final = await _send(router, 4)

    _update(router, raised_limit)
    arrival: Final = await _send(router, 1)

    assert provider.active == expected_active
    await _finish(provider, queued + arrival)


@pytest.mark.asyncio
async def test_lowered_max_parallel_requests_counts_the_requests_already_in_flight(provider: _GatedProvider):
    router: Final = Router(model_list=[_deployment(3)], num_retries=0)
    in_flight: Final = await _send(router, 3)

    _update(router, 1)
    late: Final = await _send(router, 1)

    assert provider.active == 3
    await _finish(provider, in_flight + late)


@pytest.mark.asyncio
async def test_max_parallel_requests_set_again_counts_the_requests_that_ran_while_it_was_removed(
    provider: _GatedProvider,
):
    router: Final = Router(model_list=[_deployment(3)], num_retries=0)
    started_limited: Final = await _send(router, 3)
    _update(router, None)
    started_unlimited: Final = await _send(router, 2)

    _update(router, 4)
    late: Final = await _send(router, 1)

    assert provider.active == 5
    await _finish(provider, started_limited + started_unlimited + late)


@pytest.mark.asyncio
async def test_an_attempt_that_selected_its_deployment_before_an_update_waits_under_the_updated_limit(
    provider: _GatedProvider,
):
    router: Final = Router(model_list=[_deployment(3)], num_retries=0)
    selected_before_the_update: Final = _deployment(3)
    _update(router, 1)
    port: Final = router._core._port  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]  # the router's own Rust core
    in_flight: Final = await _send(router, 1)

    with pytest.raises(asyncio.TimeoutError):
        _ = await asyncio.wait_for(deployment_slot(port, selected_before_the_update, {}), timeout=0.1)  # pyright: ignore[reportUnknownArgumentType]  # see above
    await _finish(provider, in_flight)
