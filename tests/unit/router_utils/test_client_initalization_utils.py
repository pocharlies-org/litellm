import asyncio
from typing import Final

import pytest

from litellm import Router
from litellm.router_utils.client_initalization_utils import MaxParallelRequestsLimit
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
