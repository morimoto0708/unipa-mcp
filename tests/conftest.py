"""Fixtures that several test files use."""

import io
import logging
from collections.abc import Generator

import pytest

from notices_mcp.app import configure_logging


@pytest.fixture
def log() -> Generator[io.StringIO]:
    """What the server writes to its log, with the settings of the real start."""
    root = logging.getLogger()
    before = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in ("notices_mcp", "mcp", "uvicorn")}
    stream = io.StringIO()
    configure_logging(stream)
    yield stream
    root.handlers[:], root.level = before
    logging.captureWarnings(False)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
