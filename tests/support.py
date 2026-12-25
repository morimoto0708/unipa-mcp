"""Test doubles shared by the test modules."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx2
from fake_portal import BASE_URL, PASSWORD, USER_ID, FakeNotice, FakePortal
from pydantic import SecretStr

from notices_mcp.archive import Archive, Limits
from notices_mcp.board import NoticeBoard, UnreadMode
from notices_mcp.models import JST, CallContext, Deadline, ErrorCode, StateStore
from notices_mcp.pacer import Pacer
from notices_mcp.service import ListQuery, NoticeResult, NoticeService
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
        await asyncio.sleep(0)  # let others run, as a real wait does


class Bench:
    """A session in front of the fake portal, with a clock that never really waits."""

    def __init__(
        self,
        portal: FakePortal | None = None,
        store: StateStore | None = None,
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


class Desk(Bench):
    """The service in front of the fake portal. A second one on the same directory is a restart."""

    def __init__(
        self,
        directory: Path,
        portal: FakePortal,
        *,
        clock: FakeClock | None = None,
        password: str = PASSWORD,
        per_hour: int = 200,
        limits: Limits | None = None,
        free_space: Callable[[], int] | None = None,
        unread_mode: UnreadMode = UnreadMode.RESTORE,
    ) -> None:
        clock = clock or FakeClock()
        self.archive = Archive(directory, clock, limits, free_space=free_space)
        super().__init__(portal, self.archive, clock, password, per_hour)
        self.service = NoticeService(
            archive=self.archive,
            session=self.session,
            board=NoticeBoard(self.session, unread_mode),
            pacer=self.pacer,
            clock=clock,
            response_seconds=60,
        )

    def run(self, scenario: Callable[[Desk], Awaitable[None]]) -> None:
        with self.archive:
            run(self, scenario)


def run[B: Bench](bench: B, scenario: Callable[[B], Awaitable[None]]) -> None:
    async def main() -> None:
        async with asyncio.timeout(10), bench.session:  # a test that waits in vain fails
            await scenario(bench)

    asyncio.run(main())


async def listed(desk: Desk) -> list[str]:
    """The identifiers of a new list."""
    return [notice.id for notice in (await desk.service.list_notices(ListQuery())).notices]


def texts(result: NoticeResult) -> list[str]:
    return [notice.content.body_text for notice in result.notices]


def failures(result: NoticeResult) -> list[tuple[str, ErrorCode]]:
    return [(failure.id, failure.code) for failure in result.failures]


def opened(portal: FakePortal) -> list[str]:
    """The entries of the list that were opened, in order."""
    names = [request.fields.get("javax.faces.source", "") for request in portal.requests]
    return [name for name in names if name.startswith("funcForm:open:")]


def before_request(portal: FakePortal, part: str, act: Callable[[], object]) -> None:
    """Do something once, just before the portal answers a request that contains `part`."""

    def check(request: httpx2.Request) -> None:
        if part.encode() in request.content:
            portal.before_answer = None
            act()

    portal.before_answer = check


def slow_down(desk: Desk, seconds: Callable[[bytes], float]) -> None:
    """Let each answer of the portal take some time, and time out at the deadline of the call."""
    latest = Deadline(0)
    request_slot = desk.pacer.request_slot

    async def remember_deadline(deadline: Deadline) -> None:
        nonlocal latest
        await request_slot(deadline)
        latest = deadline

    def answer(request: httpx2.Request) -> None:
        needed, left = seconds(request.content), latest.remaining(desk.clock)
        desk.clock.elapsed += min(needed, left)
        if needed > left:
            desk.portal.fail_next_with = TimeoutError()

    desk.pacer.request_slot = remember_deadline
    desk.portal.before_answer = answer
