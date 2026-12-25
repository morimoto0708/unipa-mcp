import asyncio

import httpx2
import pytest
from fake_portal import PASSWORD, USER_ID, FakePortal
from support import MemoryStateStore
from test_session import Bench, run

from notices_mcp.models import CredentialsRejected, LoginStopped, NoticesError, PortalUnavailable
from notices_mcp.session import TOP_PAGE, clear_login_stop


async def expect(bench: Bench, error: type[NoticesError]) -> None:
    with pytest.raises(error):
        await bench.session.open_page(TOP_PAGE, bench.call())


def rejected_portal() -> tuple[FakePortal, MemoryStateStore]:
    """A portal that has just rejected the credentials, and the state that was kept."""
    portal, store = FakePortal(), MemoryStateStore()
    portal.password = "changed-on-the-portal"
    run(Bench(portal, store), lambda bench: expect(bench, CredentialsRejected))
    assert portal.login_attempts == 1
    return portal, store


def test_after_a_rejection_nothing_is_sent_any_more() -> None:
    async def scenario(bench: Bench) -> None:
        await expect(bench, CredentialsRejected)
        sent = len(bench.portal.requests)
        for _ in range(3):
            bench.clock.elapsed += 3600
            await expect(bench, LoginStopped)
        assert len(bench.portal.requests) == sent
        assert bench.session.login_stopped()

    bench = Bench(password="wrong")
    assert not bench.session.login_stopped()
    run(bench, scenario)
    assert bench.portal.login_attempts == 1


def test_the_stop_survives_a_restart() -> None:
    portal, store = rejected_portal()
    bench = Bench(portal, store)
    assert bench.session.login_stopped()
    run(bench, lambda bench: expect(bench, LoginStopped))
    assert portal.login_attempts == 1


def test_changed_credentials_lift_the_stop() -> None:
    portal, store = rejected_portal()

    async def scenario(bench: Bench) -> None:
        assert not bench.session.login_stopped()
        await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(portal, store, password="changed-on-the-portal"), scenario)
    assert portal.login_attempts == 2


def test_clearing_the_stop_lets_a_running_server_log_in_again() -> None:
    portal, store = rejected_portal()

    async def scenario(bench: Bench) -> None:
        await expect(bench, LoginStopped)
        portal.password = PASSWORD
        clear_login_stop(store)
        assert not bench.session.login_stopped()
        await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(portal, store), scenario)


def test_clearing_the_stop_works_at_once_in_the_server_that_was_rejected() -> None:
    async def scenario(bench: Bench) -> None:
        bench.portal.password = "changed-on-the-portal"
        await expect(bench, CredentialsRejected)
        bench.portal.password = PASSWORD
        clear_login_stop(bench.store)
        await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(), scenario)


def test_the_stored_stop_reveals_no_credentials() -> None:
    _, store = rejected_portal()
    _, other = rejected_portal()
    assert PASSWORD not in str(store.values)
    assert USER_ID not in str(store.values)
    assert store.values != other.values  # salted, so equal credentials look different


def test_the_stop_holds_even_if_it_cannot_be_stored() -> None:
    class BrokenStore(MemoryStateStore):
        def set(self, key: str, value: str | None) -> None:
            raise OSError("disk full")

    async def scenario(bench: Bench) -> None:
        await expect(bench, CredentialsRejected)
        await expect(bench, LoginStopped)

    bench = Bench(store=BrokenStore(), password="wrong")
    run(bench, scenario)
    assert bench.portal.login_attempts == 1


@pytest.mark.parametrize("problem", ["unknown page", "network", "cancelled"])
def test_a_login_with_an_unclear_result_pauses_for_five_minutes(problem: str) -> None:
    async def scenario(bench: Bench) -> None:
        def answer(request: httpx2.Request) -> None:
            if request.method == "POST" and problem == "network":
                raise httpx2.ReadError("lost")
            if request.method == "POST" and problem == "cancelled":
                raise asyncio.CancelledError

        bench.portal.unknown_page_after_login = problem == "unknown page"
        bench.portal.before_answer = answer
        with pytest.raises((PortalUnavailable, asyncio.CancelledError)):
            await bench.session.open_page(TOP_PAGE, bench.call())
        assert not bench.session.login_stopped()

        bench.portal.unknown_page_after_login = False
        bench.portal.before_answer = None
        sent = len(bench.portal.requests)
        bench.clock.elapsed += 290
        await expect(bench, PortalUnavailable)
        assert len(bench.portal.requests) == sent
        bench.clock.elapsed += 11
        await bench.session.open_page(TOP_PAGE, bench.call())

    run(Bench(), scenario)


def test_maintenance_before_the_login_form_causes_neither_a_stop_nor_a_pause() -> None:
    async def scenario(bench: Bench) -> None:
        bench.portal.maintenance = True
        await expect(bench, PortalUnavailable)
        assert not bench.session.login_stopped()
        bench.portal.maintenance = False
        await bench.session.open_page(TOP_PAGE, bench.call())

    bench = Bench()
    run(bench, scenario)
    assert bench.portal.login_attempts == 1
