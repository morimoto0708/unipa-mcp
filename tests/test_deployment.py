"""The files that build and run the container. The container itself is tested by hand (6.3)."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from notices_mcp.__main__ import GRACE_SECONDS
from notices_mcp.app import FINISH_SECONDS
from notices_mcp.config import FILE_SETTINGS
from notices_mcp.first_start import SERVER_USER
from notices_mcp.models import AlertCode

ROOT = Path(__file__).parents[1]
DOCKER = shutil.which("docker")


def compose(
    env_file: Path = ROOT / ".env.example", directory: Path = ROOT, **variables: str
) -> dict[str, Any]:
    """The service configuration as Compose understands it. This needs no Docker rights."""
    if DOCKER is None:
        pytest.skip("Docker Compose is not installed")
    result = subprocess.run(  # noqa: S603
        [DOCKER, "compose", "--env-file", str(env_file), "config", "--format", "json"],
        cwd=directory,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"} | variables,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_the_container_has_no_rights_that_it_does_not_need() -> None:
    [service] = compose()["services"].values()
    assert service["read_only"]
    assert service["cap_drop"] == ["ALL"]
    assert service["cap_add"] == ["CHOWN", "SETGID", "SETUID"]  # to leave root, see first_start
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert "privileged" not in service
    assert "user" not in service  # the program leaves root itself


def test_only_the_host_itself_can_reach_the_port() -> None:
    [service] = compose()["services"].values()
    [port] = service["ports"]
    assert (port["host_ip"], port["published"], port["target"]) == ("127.0.0.1", "8765", 8000)


def test_the_port_can_be_opened_for_a_proxy_in_the_same_network() -> None:
    [service] = compose(HOST_ADDRESS="192.168.1.20", HOST_PORT="9000")["services"].values()
    [port] = service["ports"]
    assert (port["host_ip"], port["published"], port["target"]) == ("192.168.1.20", "9000", 8000)


def test_the_container_is_not_killed_before_the_server_has_stopped() -> None:
    [service] = compose()["services"].values()
    assert service["stop_grace_period"] == "1m15s"
    assert GRACE_SECONDS + FINISH_SECONDS <= 70


def test_the_compose_file_needs_no_other_file_of_the_project() -> None:
    config = compose()
    [service] = config["services"].values()
    assert service["pull_policy"] == "never"  # nobody else's image of this name
    assert "build" not in service
    assert not config.keys() & {"secrets", "configs", "volumes"}
    assert "\nname:" not in (ROOT / "docker-compose.yml").read_text()  # one project per directory


def test_the_archive_and_the_configuration_are_directories_next_to_the_compose_file() -> None:
    [service] = compose()["services"].values()
    assert {(each["type"], each["source"], each["target"]) for each in service["volumes"]} == {
        ("bind", str(ROOT / "data"), "/data"),
        ("bind", str(ROOT / "config"), "/config"),
    }


def test_credentials_in_the_compose_file_reach_the_server_unchanged(tmp_path: Path) -> None:
    text = (ROOT / "docker-compose.yml").read_text()
    user_id, password = "0123456", "a$b #c'd\\"
    for name, value in (("PORTAL_USER_ID", user_id), ("PORTAL_PASSWORD", password)):
        written = value.replace("$", "$$").replace("'", "''")
        text = text.replace(f"${{{name}:?set it in .env}}", f"'{written}'")
    (tmp_path / "docker-compose.yml").write_text(text)
    [service] = compose(directory=tmp_path)["services"].values()
    assert service["environment"]["PORTAL_USER_ID"] == user_id
    assert service["environment"]["PORTAL_PASSWORD"] == password.replace("$", "$$")


def test_the_credentials_reach_the_server_unchanged(tmp_path: Path) -> None:
    password = 'a$b${c}#d"e\\f g'
    example = (ROOT / ".env.example").read_text()
    (tmp_path / ".env").write_text(example.replace("your password", password))
    [service] = compose(env_file=tmp_path / ".env")["services"].values()
    assert service["environment"] == {
        "PORTAL_BASE_URL": "https://portal.example/uprx/",
        "PORTAL_USER_ID": "your user ID",
        # Compose shows values so that they could be read again, with every $ doubled
        "PORTAL_PASSWORD": password.replace("$", "$$"),
    }


def test_the_image_contains_only_what_it_needs() -> None:
    allowed = {
        line[1:].rstrip("/")
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    }
    assert allowed == {"src", "pyproject.toml", "uv.lock", "README.md"}
    dockerfile = (ROOT / "Dockerfile").read_text()
    copied = {
        source
        for line in re.findall(r"^COPY (?!--from)(.+)$", dockerfile, re.MULTILINE)
        for source in line.split()[:-1]
    }
    assert copied == allowed
    assert not re.search(r"password|token|secret|^ARG|^ADD", dockerfile, re.I | re.M)
    assert f"-o {SERVER_USER} -g {SERVER_USER} /data /config" in dockerfile


def test_the_instructions_are_the_same_in_both_languages() -> None:
    def commands(name: str) -> list[str]:
        blocks = re.findall(r"```\w+\n(.*?)```", (ROOT / name).read_text(), re.DOTALL)
        return [re.sub(r" +# .*", "", block) for block in blocks]

    def headings(name: str) -> list[str]:
        return re.findall(
            r"^#+ ", re.sub(r"```.*?```", "", (ROOT / name).read_text(), flags=re.S), re.M
        )

    assert len(commands("README.md")) > 10
    assert commands("README.md") == commands("README.en.md")
    assert headings("README.md") == headings("README.en.md")


@pytest.mark.parametrize("name", ["README.md", "README.en.md"])
def test_the_instructions_name_only_what_exists(name: str) -> None:
    readme = (ROOT / name).read_text()
    example = (ROOT / ".env.example").read_text()
    settings = set(re.findall(r"`([A-Z]+_[A-Z_]+)[` =]", readme))
    assert settings
    assert settings <= FILE_SETTINGS | set(re.findall(r"^#? ?([A-Z_]+)=", example, re.MULTILINE))
    alerts = re.findall(r"^### (?:Alert|警告) `(\w+)`", readme, re.MULTILINE)
    assert sorted(alerts) == sorted(AlertCode)
    [(service, config)] = compose()["services"].items()
    assert f"docker build -t {config['image']} ." in readme
    assert f"docker save {config['image']} |" in readme
    assert f"docker compose exec {service} python -m notices_mcp clear-login-stop" in readme
    run = f"docker compose run --rm -T --entrypoint python {service} - /data"
    assert run in readme
    assert run in (ROOT / "tools" / "dummy_archive.py").read_text()
