"""The only gate to the portal: one lane, two intervals, and one hourly limit."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from notices_mcp.models import (
    JST,
    Clock,
    Deadline,
    DeadlineReached,
    HourlyLimitReached,
    StateStore,
)

_HOUR = timedelta(hours=1)
_logger = logging.getLogger(__name__)


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(JST)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class Pacer:
    def __init__(
        self,
        store: StateStore,
        clock: Clock,
        *,
        call_interval: float,
        request_interval: float,
        requests_per_hour: int,
    ) -> None:
        self._store = store
        self._clock = clock
        self._call_interval = call_interval
        self.request_interval = request_interval
        self._requests_per_hour = requests_per_hour
        self._lane = asyncio.Lock()
        self._request_turn = asyncio.Lock()
        self._sent = deque(store.requests_since(clock.now() - _HOUR))
        self._next_call_at = self._after_restart(call_interval)
        self._next_request_at = self._after_restart(request_interval)

    def _after_restart(self, interval: float) -> float:
        """When an interval ends that began with the last request of an earlier process."""
        if not self._sent:
            return 0.0
        passed = (self._clock.now() - self._sent[-1]).total_seconds()
        return self._clock.monotonic() + interval - max(0.0, passed)

    @asynccontextmanager
    async def lane(self, deadline: Deadline) -> AsyncGenerator[None]:
        """Admit one tool call at a time, and wait out the interval since the previous one."""
        await self._acquire(self._lane, deadline)
        try:
            await self._wait_until(self._next_call_at, deadline)
            self._next_call_at = self._clock.monotonic() + self._call_interval
            yield
        finally:
            self._lane.release()

    @property
    def in_use(self) -> bool:
        return self._lane.locked()

    async def request_slot(self, deadline: Deadline) -> None:
        """Wait for the next request's turn and count it. Call once per HTTP request."""
        await self._acquire(self._request_turn, deadline)
        try:
            self._check_hourly_limit()
            await self._wait_until(self._next_request_at, deadline)
            self._next_request_at = self._clock.monotonic() + self.request_interval
            self._count(self._clock.now())
        finally:
            self._request_turn.release()

    def remaining(self) -> int:
        """How many requests the current hour still allows."""
        self._forget_old_requests()
        return max(0, self._requests_per_hour - len(self._sent))

    def available_at(self, requests: int = 1) -> datetime | None:
        """When the hourly limit allows this many requests; None if it does now."""
        requests = min(requests, self._requests_per_hour)
        missing = requests - self.remaining()
        return self._sent[missing - 1] + _HOUR if missing > 0 else None

    def _check_hourly_limit(self) -> None:
        available_at = self.available_at()
        if available_at is not None:
            raise HourlyLimitReached(available_at)

    def _count(self, at: datetime) -> None:
        self._sent.append(at)
        try:
            self._store.log_request(at)
        except Exception as error:  # the limit still holds in memory
            _logger.warning("request time not stored: %s", type(error).__name__)

    def _forget_old_requests(self) -> None:
        limit = self._clock.now() - _HOUR
        while self._sent and self._sent[0] <= limit:
            self._sent.popleft()

    async def _wait_until(self, moment: float, deadline: Deadline) -> None:
        wait = moment - self._clock.monotonic()
        if wait > deadline.remaining(self._clock):
            raise DeadlineReached("the wait for the portal would exceed the response time")
        if wait > 0:
            await self._clock.sleep(wait)

    async def _acquire(self, lock: asyncio.Lock, deadline: Deadline) -> None:
        try:
            async with asyncio.timeout(deadline.remaining(self._clock)):
                await lock.acquire()
        except TimeoutError:
            raise DeadlineReached("another call is using the portal") from None
