"""The first start: the server leaves root and creates the files that are missing."""

import os
import stat
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

from notices_mcp.config import FILE_SETTINGS, Settings
from notices_mcp.first_start import SERVER_USER, create_missing_files, leave_root


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_first_start_creates_the_settings_and_a_token(tmp_path: Path) -> None:
    created = create_missing_files(tmp_path)
    assert {path.name for path in created} == {"config.toml", "mcp_token"}
    assert set(tmp_path.iterdir()) == set(created)
    assert {mode(path) for path in created} == {0o600}
    assert len((tmp_path / "mcp_token").read_text().strip()) == 64
    assert tomllib.loads((tmp_path / "config.toml").read_text()) == {}  # only comments


def test_every_first_start_has_another_token(tmp_path: Path) -> None:
    tokens: set[str] = set()
    for name in "ab":
        (tmp_path / name).mkdir()
        create_missing_files(tmp_path / name)
        tokens.add((tmp_path / name / "mcp_token").read_text())
    assert len(tokens) == 2


def test_a_later_start_changes_nothing_and_replaces_only_what_is_gone(tmp_path: Path) -> None:
    create_missing_files(tmp_path)
    (tmp_path / "config.toml").write_text("REQUESTS_PER_HOUR = 50\n")
    token = (tmp_path / "mcp_token").read_text()
    assert create_missing_files(tmp_path) == []
    assert (tmp_path / "mcp_token").read_text() == token
    (tmp_path / "mcp_token").unlink()
    assert create_missing_files(tmp_path) == [tmp_path / "mcp_token"]
    assert (tmp_path / "mcp_token").read_text() != token
    assert (tmp_path / "config.toml").read_text() == "REQUESTS_PER_HOUR = 50\n"


def test_the_created_settings_show_every_name_with_its_default(tmp_path: Path) -> None:
    create_missing_files(tmp_path)
    lines = (tmp_path / "config.toml").read_text().splitlines()
    shown = tomllib.loads("\n".join(line[2:] for line in lines if " = " in line))
    defaults = {name: Settings.model_fields[name.lower()].default for name in FILE_SETTINGS}
    assert shown == defaults


class System:
    """Stands in for the calls that only root may make, and notes them in their order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, user: int) -> None:
        self.calls: list[tuple[object, ...]] = []
        monkeypatch.setattr(os, "geteuid", lambda: user)
        for name in ("chown", "setgroups", "setgid", "setuid"):
            monkeypatch.setattr(os, name, self._note(name))

    def _note(self, name: str) -> Callable[..., None]:
        def note(*arguments: object) -> None:
            self.calls.append((name, *arguments))

        return note


def test_root_hands_over_new_directories_and_gives_up_its_rights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.chmod(0o755)
    system = System(monkeypatch, user=0)
    leave_root([tmp_path, tmp_path / "missing"])
    assert system.calls == [
        ("chown", tmp_path, SERVER_USER, SERVER_USER),
        ("setgroups", []),
        ("setgid", SERVER_USER),
        ("setuid", SERVER_USER),  # last, as nothing else is allowed after it
    ]
    assert mode(tmp_path) == 0o700


def test_a_directory_of_the_server_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.chmod(0o750)
    monkeypatch.setattr("notices_mcp.first_start.SERVER_USER", tmp_path.stat().st_uid)
    system = System(monkeypatch, user=0)
    leave_root([tmp_path])
    assert "chown" not in {call[0] for call in system.calls}
    assert mode(tmp_path) == 0o750


def test_another_user_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system = System(monkeypatch, user=1000)
    leave_root([tmp_path])
    assert system.calls == []
