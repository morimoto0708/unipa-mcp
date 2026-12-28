import asyncio
from datetime import timedelta

import pytest
from support import FakeClock, MemoryStateStore

from notices_mcp.models import Deadline, DeadlineReached, HourlyLimitReached
from notices_mcp.pacer import Pacer


def make_pacer(
    clock: FakeClock, store: MemoryStateStore | None = None, per_hour: int = 200
) -> Pacer:
    return Pacer(
        store or MemoryStateStore(),
        clock,
        call_interval=10,
        request_interval=1,
        requests_per_hour=per_hour,
    )


def test_calls_start_ten_seconds_apart() -> None:
    async def scenario() -> list[float]:
        clock = FakeClock()
        pacer = make_pacer(clock)
        starts: list[float] = []
        for _ in range(3):
            async with pacer.lane(Deadline.after(60, clock)):
                starts.append(clock.elapsed)
                clock.elapsed += 3
        return starts

    assert asyncio.run(scenario()) == [0, 10, 20]


def test_only_one_call_is_in_the_lane() -> None:
    async def scenario() -> int:
        clock = FakeClock()
        pacer = make_pacer(clock)
        inside = 0
        most = 0

        async def call() -> None:
            nonlocal inside, most
            async with pacer.lane(Deadline.after(600, clock)):
                inside += 1
                most = max(most, inside)
                await asyncio.sleep(0)
                inside -= 1

        await asyncio.gather(*(call() for _ in range(5)))
        return most

    assert asyncio.run(scenario()) == 1


def test_a_call_that_would_wait_past_its_deadline_gives_up_at_once() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        pacer = make_pacer(clock)
        async with pacer.lane(Deadline.after(60, clock)):
            pass
        with pytest.raises(DeadlineReached):
            async with pacer.lane(Deadline.after(5, clock)):
                pytest.fail("entered the lane")
        assert clock.elapsed == 0
        async with pacer.lane(Deadline.after(60, clock)):
            assert clock.elapsed == 10

    asyncio.run(scenario())


def test_a_call_stops_waiting_for_a_busy_lane_at_its_deadline() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        pacer = make_pacer(clock)
        async with pacer.lane(Deadline.after(60, clock)):
            with pytest.raises(DeadlineReached):
                async with pacer.lane(Deadline.after(0.01, clock)):
                    pytest.fail("entered the lane")
        async with pacer.lane(Deadline.after(60, clock)):
            pass

    asyncio.run(scenario())


def test_the_lane_is_free_again_after_a_failure() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        pacer = make_pacer(clock)
        with pytest.raises(ValueError, match="broken"):
            async with pacer.lane(Deadline.after(60, clock)):
                raise ValueError("broken")
        async with pacer.lane(Deadline.after(60, clock)):
            pass

    asyncio.run(scenario())


def test_requests_are_one_second_apart_and_all_counted() -> None:
    async def scenario() -> tuple[list[float], int]:
        clock = FakeClock()
        pacer = make_pacer(clock)
        times: list[float] = []
        for _ in range(4):
            await pacer.request_slot(Deadline.after(60, clock))
            times.append(clock.elapsed)
        return times, pacer.remaining()

    assert asyncio.run(scenario()) == ([0, 1, 2, 3], 196)


def test_a_request_that_would_wait_past_the_deadline_is_not_counted() -> None:
    async def scenario() -> int:
        clock = FakeClock()
        pacer = make_pacer(clock)
        await pacer.request_slot(Deadline.after(60, clock))
        with pytest.raises(DeadlineReached):
            await pacer.request_slot(Deadline.after(0.5, clock))
        return pacer.remaining()

    assert asyncio.run(scenario()) == 199


def test_the_hourly_limit_says_when_access_returns_and_then_allows_it() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        first = clock.now()
        pacer = make_pacer(clock, per_hour=3)
        for _ in range(3):
            await pacer.request_slot(Deadline.after(60, clock))
        assert pacer.remaining() == 0
        with pytest.raises(HourlyLimitReached) as caught:
            await pacer.request_slot(Deadline.after(60, clock))
        assert caught.value.available_at == first + timedelta(hours=1)
        assert pacer.available_at() == caught.value.available_at

        clock.elapsed = 3599
        assert pacer.remaining() == 0
        clock.elapsed = 3600
        assert pacer.remaining() == 1
        assert pacer.available_at() is None
        await pacer.request_slot(Deadline.after(60, clock))

    asyncio.run(scenario())


def test_the_hourly_limit_survives_a_restart() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        store = MemoryStateStore()
        before = make_pacer(clock, store, per_hour=2)
        for _ in range(2):
            await before.request_slot(Deadline.after(60, clock))
        after = make_pacer(clock, store, per_hour=2)
        with pytest.raises(HourlyLimitReached):
            await after.request_slot(Deadline.after(60, clock))

    asyncio.run(scenario())


def test_requests_are_counted_even_if_they_cannot_be_stored() -> None:
    class BrokenStore(MemoryStateStore):
        def log_request(self, at: object) -> None:
            raise OSError("disk full")

    async def scenario() -> int:
        clock = FakeClock()
        pacer = make_pacer(clock, BrokenStore())
        await pacer.request_slot(Deadline.after(60, clock))
        await pacer.request_slot(Deadline.after(60, clock))
        return pacer.remaining()

    assert asyncio.run(scenario()) == 198


def test_it_is_known_when_several_requests_will_be_possible() -> None:
    clock, store = FakeClock(), MemoryStateStore()
    start = clock.now()

    async def scenario() -> None:
        pacer = Pacer(store, clock, call_interval=0, request_interval=60, requests_per_hour=5)
        for _ in range(4):
            await pacer.request_slot(Deadline.after(600, clock))
        assert pacer.available_at() is None
        assert pacer.available_at(1) is None
        assert pacer.available_at(2) == start + timedelta(hours=1)
        assert pacer.available_at(4) == start + timedelta(hours=1, minutes=2)
        assert pacer.available_at(99) == pacer.available_at(5)  # more is never possible

    asyncio.run(scenario())


def test_the_intervals_survive_a_restart() -> None:
    async def scenario() -> None:
        clock, store = FakeClock(), MemoryStateStore()
        deadline = Deadline.after(60, clock)
        async with make_pacer(clock, store).lane(deadline):
            await make_pacer(clock, store).request_slot(deadline)
        clock.elapsed += 0.25
        after = make_pacer(clock, store)
        await after.request_slot(deadline)
        assert clock.elapsed == 1
        after = make_pacer(clock, store)
        async with after.lane(deadline):
            assert clock.elapsed == 11

    asyncio.run(scenario())
