"""The commands of the server: `python -m notices_mcp serve` and `clear-login-stop`."""

import argparse
import logging
import os
import signal
import socket
import sqlite3
import sys
from collections.abc import Sequence
from typing import override

import uvicorn

from notices_mcp.app import App, configure_logging, create_app, open_archive
from notices_mcp.archive import ArchiveError
from notices_mcp.config import Settings, SettingsError, directories, load_settings
from notices_mcp.first_start import create_missing_files, leave_root
from notices_mcp.pacer import SystemClock
from notices_mcp.session import clear_login_stop

GRACE_SECONDS = 5  # for open requests; after them the app has its own time to finish

_logger = logging.getLogger("notices_mcp")


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="notices_mcp")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="start the server")
    serve.add_argument("--host", default="127.0.0.1", help="address to listen on")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser(
        "clear-login-stop", help="allow logins again after the portal rejected the credentials"
    )
    chosen = parser.parse_args(arguments)
    try:
        archive, configuration = directories(os.environ)
        leave_root([archive, configuration])
        if chosen.command == "serve":
            for path in create_missing_files(configuration):
                print(f"created {path}", flush=True)
    except OSError as error:
        print(
            "the directories of the archive and the configuration cannot be prepared:"
            f" {type(error).__name__}",
            file=sys.stderr,
        )
        return 1
    try:
        settings = load_settings(os.environ)
        if chosen.command == "serve":
            return _serve(settings, chosen.host, chosen.port)
        return _clear_login_stop(settings)
    except SettingsError as error:
        print(error, file=sys.stderr)
        return 2
    except ArchiveError as error:
        print(f"the archive cannot be used: {error}", file=sys.stderr)
    except (OSError, sqlite3.Error) as error:
        print(f"the archive cannot be used: {type(error).__name__}", file=sys.stderr)
    return 1


def _serve(settings: Settings, host: str, port: int) -> int:
    configure_logging(sys.stdout)
    # uvicorn stops in order, and then raises the signal once more for this handler.
    signal.signal(signal.SIGTERM, _exit)
    clock = SystemClock()
    with open_archive(settings, clock) as archive:
        server = Server(
            uvicorn.Config(
                create_app(settings, archive, clock=clock),
                host=host,
                port=port,
                lifespan="on",
                ws="none",
                log_config=None,
                access_log=False,
                server_header=False,
                timeout_graceful_shutdown=GRACE_SECONDS,
            )
        )
        _logger.info("starting on port %d", port)
        try:
            server.run()
        except KeyboardInterrupt:
            pass
        finally:
            _logger.info("stopped")
        return 0 if server.started else 1


class Server(uvicorn.Server):
    """Tells the app at once when it stops; uvicorn does that only after the open requests."""

    @override
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if isinstance(self.config.app, App):
            self.config.app.stop()
        await super().shutdown(sockets)


def _exit(*_: object) -> None:
    raise SystemExit(0)


def _clear_login_stop(settings: Settings) -> int:
    with open_archive(settings, SystemClock(), beside_server=True) as archive:
        if clear_login_stop(archive):
            print("The login stop is cleared. The next tool call logs in again.")
        else:
            print("No login stop is stored. If the alert remains, restart the server.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
