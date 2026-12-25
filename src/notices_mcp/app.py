"""Puts the server together: wiring, access control, health check, start and stop, and log."""

import asyncio
import hmac
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any, TextIO, override

import httpx2
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from notices_mcp.archive import MEGABYTE, Archive, Limits
from notices_mcp.board import NoticeBoard
from notices_mcp.config import Settings
from notices_mcp.models import Clock
from notices_mcp.pacer import Pacer
from notices_mcp.service import NoticeService
from notices_mcp.session import PortalSession
from notices_mcp.tools import create_server

HEALTH_PATH = "/healthz"
FINISH_SECONDS = 60  # one answer that is slow, a new login, and the restoration

_logger = logging.getLogger(__name__)


def open_archive(settings: Settings, clock: Clock, *, beside_server: bool = False) -> Archive:
    limits = Limits(
        archive_bytes=settings.archive_limit_mb * MEGABYTE,
        file_bytes=settings.max_archive_file_bytes,
        spool_bytes=settings.spool_limit_mb * MEGABYTE,
    )
    return Archive(settings.archive_dir, clock, limits, beside_server=beside_server)


def create_app(
    settings: Settings,
    archive: Archive,
    *,
    clock: Clock,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> App:
    pacer = Pacer(
        archive,
        clock,
        call_interval=settings.call_interval_seconds,
        request_interval=settings.request_interval_seconds,
        requests_per_hour=settings.requests_per_hour,
    )
    session = PortalSession(
        base_url=settings.portal_base_url,
        user_id=settings.portal_user_id,
        password=settings.portal_password,
        pacer=pacer,
        store=archive,
        clock=clock,
        transport=transport,
    )
    service = NoticeService(
        archive=archive,
        session=session,
        board=NoticeBoard(session),
        pacer=pacer,
        clock=clock,
        response_seconds=settings.response_time_seconds,
    )
    server = create_server(
        service,
        max_text_chars=settings.max_text_chars,
        max_binary_bytes=settings.max_binary_bytes,
    )
    hosts = ["localhost", "127.0.0.1", *filter(None, [settings.public_host])]
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[*hosts, *(f"{host}:*" for host in hosts)],
            allowed_origins=[f"https://{host}" for host in hosts[2:]],
        ),
    )
    app.add_route(HEALTH_PATH, _health, methods=["GET"])
    app.router.redirect_slashes = False  # it would lead to an address without HTTPS
    run_server = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(starlette: Starlette) -> AsyncGenerator[Any]:
        async with session, run_server(starlette) as state:
            service.restore_leftovers()
            yield state
            try:
                async with asyncio.timeout(FINISH_SECONDS):
                    await service.finish()
            except TimeoutError:
                _logger.warning(
                    "stopped while the portal was in use; the next start restores what is left"
                )

    app.router.lifespan_context = lifespan
    return App(_TokenCheck(app, settings.mcp_token), settings.public_path, service.stop)


async def _health(_: Request) -> Response:
    return JSONResponse({"status": "ok"})


class App:
    """The whole application, as the web server sees it.

    It removes the public path from addresses, unless the reverse proxy has done that already.
    """

    def __init__(self, app: ASGIApp, prefix: str, stop: Callable[[], None]) -> None:
        self._app = app
        self._prefix = prefix
        self._stop = stop

    def stop(self) -> None:
        """Announce the end, so that running calls use the time that is left to restore notices."""
        self._stop()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._prefix and scope.get("path", "").startswith(f"{self._prefix}/"):
            scope = {**scope, "path": scope["path"].removeprefix(self._prefix)}
        await self._app(scope, receive, send)


class _TokenCheck:
    """Lets only requests with the token through. The address of a request is never looked at."""

    def __init__(self, app: ASGIApp, token: SecretStr) -> None:
        self._app = app
        self._token = token.get_secret_value().encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan" and not self._is_allowed(scope):
            _logger.info("a request without a valid token was refused")
            headers = {"WWW-Authenticate": "Bearer"}
            response = JSONResponse({"error": "unauthorized"}, status_code=401, headers=headers)
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _is_allowed(self, scope: Scope) -> bool:
        if scope["type"] != "http":
            return False
        if scope["path"] == HEALTH_PATH and scope["method"] == "GET":
            return True
        sent = Headers(scope=scope).getlist("authorization")
        if len(sent) != 1:
            return False
        scheme, _, token = sent[0].partition(" ")
        # Starlette decodes headers as Latin-1, so this gives the bytes that were sent.
        return scheme.lower() == "bearer" and hmac.compare_digest(
            token.encode("latin-1"), self._token
        )


# --- Log -----------------------------------------------------------------------------------


class LogFormatter(logging.Formatter):
    """Writes messages of libraries without their values, which could be secret or private.

    Of an exception only the type is written. Some libraries put values into the text themselves,
    but only after its first line.
    """

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    @override
    def format(self, record: logging.LogRecord) -> str:
        if record.name.partition(".")[0] == __name__.partition(".")[0]:
            text = record.getMessage()
        elif record.name == "py.warnings":  # "path:line: Category: message"
            text = ":".join(record.getMessage().split(":", 3)[:3])
        elif isinstance(record.msg, str):
            text = record.msg.partition("\n")[0]
        else:
            text = type(record.msg).__name__
        if record.exc_info and record.exc_info[0]:
            text = f"{text} ({record.exc_info[0].__name__})"
        plain = logging.LogRecord(
            record.name, record.levelno, record.pathname, record.lineno, text, None, None
        )
        plain.created, plain.msecs = record.created, record.msecs
        return super().format(plain)


def configure_logging(stream: TextIO) -> None:
    handler = logging.StreamHandler(stream)
    handler.setFormatter(LogFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("notices_mcp").setLevel(logging.INFO)
    logging.captureWarnings(True)
