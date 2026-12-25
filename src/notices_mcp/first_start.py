"""What happens before the settings are read: the server leaves root and creates missing files."""

import os
import secrets
from collections.abc import Iterable
from pathlib import Path

from notices_mcp.config import CONFIG_FILE, TOKEN_FILE

SERVER_USER = 10001


def leave_root(directories: Iterable[Path]) -> None:
    """Continue as the server's own user, who gets the directories.

    Docker creates the directories of a new installation for root. Outside a container the server
    is not started as root, and nothing happens.
    """
    if os.geteuid() != 0:
        return
    new = [each for each in directories if each.is_dir() and each.stat().st_uid != SERVER_USER]
    for directory in new:
        os.chown(directory, SERVER_USER, SERVER_USER)
    os.setgroups([])
    os.setgid(SERVER_USER)
    os.setuid(SERVER_USER)
    for directory in new:
        directory.chmod(0o700)


def create_missing_files(directory: Path) -> list[Path]:
    """Create the settings, all of them commented out, and a random token. Keep what is there."""
    settings = Path(__file__).with_name("default_config.toml").read_text(encoding="utf-8")
    created: list[Path] = []
    for name, content in (
        (CONFIG_FILE, settings),
        (TOKEN_FILE, f"{secrets.token_hex(32)}\n"),
    ):
        path = directory / name
        if path.exists():
            continue
        draft = path.with_name(f".{name}.new")  # so that a full disk leaves no half file behind
        draft.unlink(missing_ok=True)
        draft.touch(mode=0o600)
        draft.write_text(content, encoding="utf-8")
        draft.replace(path)
        created.append(path)
    return created
