import asyncio
from collections import deque
from types import TracebackType
from typing import Final


class MaxParallelRequestsLimit:
    """A deployment's max_parallel_requests slots: a caller arriving while every slot is in use waits
    (FIFO, cancellable) for one to free up."""

    def __init__(self, max_parallel_requests: int, model_id: str, model_group: str) -> None:
        self.max_parallel_requests: Final = max_parallel_requests
        self.model_id: Final = model_id
        self.model_group: Final = model_group
        self.in_flight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.release()

    async def acquire(self) -> None:
        if self.in_flight < self.max_parallel_requests and not self._waiters:
            self.in_flight += 1
            return
        waiter: Final = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                self.release()
            else:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
            raise

    def release(self) -> None:
        self.in_flight -= 1
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                self.in_flight += 1
                waiter.set_result(None)
                return
