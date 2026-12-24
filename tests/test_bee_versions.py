"""The two bundled Bee nodes can run different versions (#811).

Both `bee` and `bee-dev` in docker-compose.host.yml used BEE_VERSION, so
raising it upgraded production and staging on the same deploy, and staging
could not be tried first. `bee-dev` now reads BEE_DEV_VERSION and falls back
to BEE_VERSION, so a host that sets neither, or only BEE_VERSION, behaves as
before.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
HOST_COMPOSE = ROOT / "docker-compose.host.yml"


def _services():
    return yaml.safe_load(HOST_COMPOSE.read_text())["services"]


def test_production_node_reads_bee_version():
    assert _services()["bee"]["image"] == "ethersphere/bee:${BEE_VERSION:-2.8.1}"


def test_staging_node_reads_its_own_version_with_fallback():
    assert _services()["bee-dev"]["image"] == (
        "ethersphere/bee:${BEE_DEV_VERSION:-${BEE_VERSION:-2.8.1}}"
    )


def test_readme_documents_both_variables():
    readme = (ROOT / "README.md").read_text()
    assert "| `BEE_VERSION` |" in readme
    assert "| `BEE_DEV_VERSION` | falls back to `BEE_VERSION` |" in readme


def _compose_available():
    if not shutil.which("docker"):
        return False
    try:
        subprocess.run(["docker", "compose", "version"], capture_output=True,
                       check=True, timeout=20)
    except (subprocess.SubprocessError, OSError):
        return False
    return True


@pytest.mark.skipif(not _compose_available(), reason="needs the docker compose CLI")
@pytest.mark.parametrize("env, bee, bee_dev", [
    ({}, "2.8.1", "2.8.1"),
    ({"BEE_VERSION": "2.8.5"}, "2.8.5", "2.8.5"),
    ({"BEE_DEV_VERSION": "2.8.5"}, "2.8.1", "2.8.5"),
    ({"BEE_VERSION": "2.8.5", "BEE_DEV_VERSION": "2.8.1"}, "2.8.5", "2.8.1"),
    ({"BEE_VERSION": "2.8.5", "BEE_DEV_VERSION": ""}, "2.8.5", "2.8.5"),
])
def test_compose_resolves_each_node_version(env, bee, bee_dev):
    """Compose itself resolves the images (nested defaults included).

    Only PATH and HOME are passed on (the docker CLI finds its compose plugin
    under HOME), and the env file is empty, so the caller's environment and
    any local compose env file cannot change the result. `config` only
    renders; it starts nothing.
    """
    run_env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
               "COMPOSE_PROFILES": "bee", **env}
    out = subprocess.run(
        ["docker", "compose", "-f", str(HOST_COMPOSE), "--env-file", os.devnull,
         "config", "--format", "json"],
        capture_output=True, text=True, env=run_env, timeout=60, check=True,
    ).stdout
    services = json.loads(out)["services"]
    assert services["bee"]["image"] == f"ethersphere/bee:{bee}"
    assert services["bee-dev"]["image"] == f"ethersphere/bee:{bee_dev}"
