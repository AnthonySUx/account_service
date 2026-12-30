import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def compose_model(profile):
    if not shutil.which("docker"):
        pytest.skip("Docker CLI is required to render production Compose")
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose is required to render production Compose")
    env = {
        name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")
    }
    env.update(
        MYSQL_PASSWORD="config-test-app-placeholder",
        MYSQL_ROOT_PASSWORD="config-test-root-placeholder",
        SERVICE_ID="config-test-id-placeholder",
        AUTH_SECRET="config-test-auth-placeholder",
        PUBLIC_HOSTNAME="",
        TUNNEL_TOKEN="",
    )
    command = ["docker", "compose", "--env-file", os.devnull, "-f", "docker-compose.prod.yml"]
    if profile:
        command.extend(("--profile", profile))
    return json.loads(
        subprocess.run(
            [*command, "config", "--format", "json"], cwd=ROOT, env=env,
            check=True, capture_output=True, text=True,
        ).stdout
    )


@pytest.mark.parametrize("profile", ["", "caddy", "tunnel"])
def test_compose_networks_ports_and_secrets(profile):
    model = compose_model(profile)
    assert model["name"] == "account-service-prod"
    assert not any(relation.get("external") for relation in model["networks"].values())
    assert not any(volume.get("external") for volume in model["volumes"].values())
    assert model["networks"]["database"]["internal"]
    services = model["services"]
    assert set(services) == {"mysql", "api"} | ({profile} if profile else set())
    assert set(services["mysql"]["networks"]) == {"database"}
    assert set(services["api"]["networks"]) == {"database", "edge"}
    assert not any(services[service].get("ports") for service in ("mysql", "api"))
    api_env = services["api"]["environment"]
    assert "MYSQL_ROOT_PASSWORD" not in api_env
    assert "TUNNEL_TOKEN" not in api_env
    assert api_env["API_DOCS_ENABLED"] == "false"
    for service in services.values():
        assert "container_name" not in service
        assert service["restart"] == "unless-stopped"
        assert service["mem_limit"]
        assert service["logging"]["options"]["max-size"]
        assert service["healthcheck"]["test"]
        assert service["stop_grace_period"]
    if profile:
        assert set(services[profile]["networks"]) == {"edge"}
    if profile == "caddy":
        assert {int(port["published"]) for port in services[profile]["ports"]} == {80, 443}
    if profile == "tunnel":
        assert not services[profile].get("ports")
        assert "--token" not in " ".join(services[profile]["entrypoint"])


@pytest.mark.parametrize(("profile", "variable"), [("caddy", "PUBLIC_HOSTNAME"), ("tunnel", "TUNNEL_TOKEN")])
def test_missing_entry_setting_has_clear_error(profile, variable):
    entrypoint = compose_model(profile)["services"][profile]["entrypoint"][-1]
    result = subprocess.run(
        ["sh", "-ec", entrypoint.replace("$$", "$")], env={variable: ""},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert f"{variable} is required for the {profile} profile." in result.stderr


@pytest.mark.parametrize(
    ("profile", "header"),
    [("caddy", "X-Real-IP"), ("tunnel", "CF-Connecting-IP"), ("none", "")],
)
def test_init_creates_private_env_without_printing_secrets(tmp_path, profile, header):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = ROOT / "scripts" / "init_env.sh"
    helper = scripts / source.name
    shutil.copy2(source, helper)
    arguments = [helper, "--profile", profile]
    if profile != "none":
        arguments.extend(("--domain", "accounts.example.com"))
    result = subprocess.run(arguments, capture_output=True, text=True, check=True)
    path = tmp_path / ".env"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    original = path.read_text()
    values = dict(line.split("=", 1) for line in original.splitlines())
    assert values["TRUSTED_PROXY_IP_HEADER"] == header
    assert values["COMPOSE_PROFILES"] == ("" if profile == "none" else profile)
    for name in ("MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD", "AUTH_SECRET"):
        assert re.fullmatch(r"[a-f0-9]{64}", values[name])
        assert values[name] not in result.stdout
        assert values[name] not in result.stderr
    assert values["SERVICE_ID"] not in result.stdout
    assert values["PET_MANAGER_SERVICE_KEYS"] == ""
    assert values["STOCK_MANAGER_SERVICE_KEYS"] == ""
    repeated = subprocess.run(arguments, capture_output=True, text=True)
    assert repeated.returncode
    assert "already exists" in repeated.stderr
    assert path.read_text() == original
    assert not list(tmp_path.glob(".env.*"))
