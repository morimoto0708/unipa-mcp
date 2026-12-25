"""Test doubles shared by the test modules."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from fake_portal import BASE_URL, PASSWORD, USER_ID, FakeNotice, FakePortal
from pydantic import SecretStr

from notices_mcp.models import JST, CallContext, Deadline
from notices_mcp.pacer import Pacer
from notices_mcp.session import PortalSession


class MemoryStateStore:
    """A StateStore that lives as long as the object, so passing it on imitates a restart."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.requests: list[datetime] = []

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.values.pop(key, None)
        else:
            self.values[key] = value

    def log_request(self, at: datetime) -> None:
        self.requests.append(at)

    def requests_since(self, at: datetime) -> list[datetime]:
        return [sent for sent in self.requests if sent > at]


class FakeClock:
    """A clock that moves only when somebody sleeps."""

    def __init__(self) -> None:
        self._start = datetime(2026, 4, 1, 7, 0, tzinfo=JST)
        self.elapsed = 0.0

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class Bench:
    """A session in front of the fake portal, with a clock that never really waits."""

    def __init__(
        self,
        portal: FakePortal | None = None,
        store: MemoryStateStore | None = None,
        clock: FakeClock | None = None,
        password: str = PASSWORD,
        per_hour: int = 200,
    ) -> None:
        self.portal = portal or FakePortal(
            [FakeNotice("marker-title", attachments={"a": b"x" * 9})]
        )
        self.store = store or MemoryStateStore()
        self.clock = clock or FakeClock()
        self.pacer = Pacer(
            self.store, self.clock, call_interval=10, request_interval=1, requests_per_hour=per_hour
        )
        self.session = PortalSession(
            base_url=BASE_URL,
            user_id=SecretStr(USER_ID),
            password=SecretStr(password),
            pacer=self.pacer,
            store=self.store,
            clock=self.clock,
            transport=self.portal.transport(),
        )

    def call(self, seconds: float = 60) -> CallContext:
        return CallContext(Deadline.after(seconds, self.clock))


def run(bench: Bench, scenario: Callable[[Bench], Awaitable[None]]) -> None:
    async def main() -> None:
        async with bench.session:
            await scenario(bench)

    asyncio.run(main())
