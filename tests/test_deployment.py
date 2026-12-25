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
from notices_mcp.config import Settings
from notices_mcp.models import AlertCode

ROOT = Path(__file__).parents[1]
DOCKER = shutil.which("docker")


def compose(**variables: str) -> dict[str, Any]:
    """The service configuration as Compose understands it. This needs no Docker rights."""
    if DOCKER is None:
        pytest.skip("Docker Compose is not installed")
    result = subprocess.run(  # noqa: S603
        [DOCKER, "compose", "--env-file", ".env.example", "config", "--format", "json"],
        cwd=ROOT,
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
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert "privileged" not in service
    assert "user" not in service  # the image sets it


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


def test_a_check_with_invented_notices_does_not_touch_the_real_archive() -> None:
    readme = (ROOT / "README.en.md").read_text()
    section = readme.partition("## Check with invented notices")[2].partition("\n## ")[0]
    exports = " ".join(re.findall(r"^export (.+)$", section, re.MULTILINE))
    variables = dict(re.findall(r"(\w+)=(\S*)", exports))
    config = compose(**variables | {"SECRETS_DIR": "/check"})
    real = compose(ARCHIVE_PATH="/srv/notices")
    assert config["name"] != real["name"]
    assert config["volumes"]["archive"]["name"] == "notices-check_archive"
    [service] = config["services"].values()
    assert [volume["type"] for volume in service["volumes"]] == ["volume"]
    assert service["ports"][0]["published"] == "8766"
    assert service["environment"]["PORTAL_BASE_URL"] == "https://portal.invalid/uprx/"


def test_the_archive_is_on_a_volume_that_can_be_moved() -> None:
    [service] = compose()["services"].values()
    [volume] = service["volumes"]
    assert (volume["type"], volume["target"]) == ("volume", "/data")
    [service] = compose(ARCHIVE_PATH="/srv/notices")["services"].values()
    [volume] = service["volumes"]
    assert (volume["type"], volume["source"]) == ("bind", "/srv/notices")


def test_secrets_come_only_as_files() -> None:
    config = compose(SECRETS_DIR="/etc/notices")
    [service] = config["services"].values()
    names = {"portal_user_id", "portal_password", "mcp_token"}
    assert {secret["source"] for secret in service["secrets"]} == names
    assert {entry["file"] for entry in config["secrets"].values()} == {
        f"/etc/notices/{name}" for name in names
    }
    assert not {name.upper() for name in names} & set(service["environment"])


def test_every_setting_can_be_changed() -> None:
    fixed = {"PORTAL_USER_ID", "PORTAL_PASSWORD", "MCP_TOKEN", "ARCHIVE_DIR"}  # see the volume
    names = {field.upper() for field in Settings.model_fields} - fixed
    changed = compose(**{name: "7" for name in names})
    [service] = changed["services"].values()
    assert service["environment"] == dict.fromkeys(names, "7")
    example = (ROOT / ".env.example").read_text()
    assert names <= set(re.findall(r"^#? ?([A-Z_]+)=", example, re.MULTILINE))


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
    assert re.search(r"^USER 10001", dockerfile, re.M)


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
    settings = set(re.findall(r"`([A-Z]+_[A-Z_]+)[`=]", readme))
    assert settings
    assert settings <= set(re.findall(r"^#? ?([A-Z_]+)=", example, re.MULTILINE))
    alerts = re.findall(r"^### (?:Alert|警告) `(\w+)`", readme, re.MULTILINE)
    assert sorted(alerts) == sorted(AlertCode)
    assert "notices_mcp clear-login-stop" in readme
    assert "notices-mcp_archive" in readme
    assert compose()["volumes"]["archive"]["name"] == "notices-mcp_archive"
