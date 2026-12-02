"""The Grafana Cloud credentials reach the compose .env through env:, not inline (#720).

The deploy step used to write /opt/swarm_connect/.env with an unquoted heredoc
holding `${{ secrets.GRAFANA_CLOUD_* }}`. Actions pastes each value into the
script text before bash runs, so a newline in a secret added lines or changed
the script, and bash expanded $, backticks and $( ) inside the values.

The values cannot simply go in the deploy step's env: either: every
`docker compose` command in that step would then see them in its shell
environment, which compose prefers over .env. So a separate step, with only
these four secrets in its env:, writes them to a file in $RUNNER_TEMP, and the
deploy step copies that file into .env after the checkout swap.
"""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from tests.deploy_env_steps import BASH, steps

STEP = "write compose env file"
NAMES = ["GRAFANA_CLOUD_PROM_USERNAME", "GRAFANA_CLOUD_API_TOKEN",
         "GRAFANA_CLOUD_LOKI_URL", "GRAFANA_CLOUD_LOKI_USERNAME"]
TEMP_NAME = "swarm_connect_compose.env"

# The deploy step's heredoc before #720, as bash saw it once Actions had pasted
# the secrets in. Frozen here so the new file can be compared with the old one.
BEFORE_720 = (
    "cat > .env << EOF\n"
    "GRAFANA_CLOUD_PROM_USERNAME={GRAFANA_CLOUD_PROM_USERNAME}\n"
    "GRAFANA_CLOUD_API_TOKEN={GRAFANA_CLOUD_API_TOKEN}\n"
    "GRAFANA_CLOUD_LOKI_URL={GRAFANA_CLOUD_LOKI_URL}\n"
    "GRAFANA_CLOUD_LOKI_USERNAME={GRAFANA_CLOUD_LOKI_USERNAME}\n"
    "EOF\n"
)

HOST_ENV = "COMPOSE_PROFILES=bee\nBEE_NAT_ADDR=203.0.113.7:1634\n"


def _secret_expr(name):
    return "${{ secrets." + name + " }}"


def _render(text, secrets):
    for name in NAMES:
        text = text.replace(_secret_expr(name), secrets.get(name, ""))
    return text


def _run(script, env, cwd):
    path = cwd / "script.sh"
    path.write_text(script)
    return subprocess.run([BASH, "-e", str(path)], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=30)


def _base_env(tmp_path):
    temp = tmp_path / "runner_temp"
    temp.mkdir(exist_ok=True)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RUNNER_TEMP": str(temp)}


def run_compose_env_step(secrets, tmp_path):
    """Run the new step as the runner would: secrets through its env: map."""
    step = steps()[STEP]
    env = _base_env(tmp_path)
    for key, value in (step.get("env") or {}).items():
        env[key] = _render(str(value), secrets)
    proc = _run(_render(step["run"], secrets), env, tmp_path)
    return proc, Path(env["RUNNER_TEMP"]) / TEMP_NAME


def deploy_env_lines():
    """The deploy step's own .env assembly, from `touch .env` up to the
    COMPOSE_PROJECT_NAME line, exactly as written in deploy.yml."""
    run = steps()["deploy"]["run"]
    start = run.index("touch .env && chmod 600 .env")
    end_marker = 'echo "COMPOSE_PROJECT_NAME=swarm_connect" >> .env'
    end = run.index(end_marker) + len(end_marker)
    return run[start:end] + "\n"


def run_deploy_env_lines(secrets, tmp_path, host_env=None):
    """Run those lines in a fake checkout, with /opt/ rewritten to tmp_path/opt/."""
    opt = tmp_path / "opt"
    checkout = opt / "swarm_connect"
    checkout.mkdir(parents=True, exist_ok=True)
    if host_env is not None:
        (opt / "swarm_connect_host.env").write_text(host_env)
    script = _render(deploy_env_lines(), secrets).replace("/opt/", f"{opt}/")
    proc = _run(script, _base_env(tmp_path), checkout)
    return proc, checkout / ".env"


def old_env_file(secrets, tmp_path, host_env=None):
    """The .env the deploy step wrote before #720, for the same secrets."""
    work = tmp_path / "before"
    work.mkdir()
    script = BEFORE_720.format(**{n: secrets.get(n, "") for n in NAMES})
    if host_env is not None:
        (work / "host.env").write_text(host_env)
        script += "cat host.env >> .env\n"
    script += 'echo "COMPOSE_PROJECT_NAME=swarm_connect" >> .env\n'
    proc = _run(script, {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, work)
    assert proc.returncode == 0, proc.stderr
    return (work / ".env").read_bytes()


PLAIN = {
    "GRAFANA_CLOUD_PROM_USERNAME": "123456",
    "GRAFANA_CLOUD_API_TOKEN": "glc_placeholderTokenAbc123+/=",
    "GRAFANA_CLOUD_LOKI_URL": "https://logs-prod-00.grafana.example/loki/api/v1/push",
    "GRAFANA_CLOUD_LOKI_USERNAME": "654321",
}
VALUE_SETS = {
    "plain": PLAIN,
    "unset": {},
    "empty": {n: "" for n in NAMES},
    "loki_unset": {k: v for k, v in PLAIN.items() if "LOKI" not in k},
}


# --- where the values go --------------------------------------------------------

def test_no_run_script_has_a_grafana_secret_expression():
    for name, step in steps().items():
        assert "secrets.GRAFANA_CLOUD" not in step.get("run", ""), name


def test_the_deploy_step_never_sees_the_grafana_secrets():
    deploy = steps()["deploy"]
    assert "GRAFANA_CLOUD" not in deploy.get("run", "")
    assert not any("GRAFANA_CLOUD" in str(k) + str(v) for k, v in (deploy.get("env") or {}).items())


def test_only_the_compose_env_step_holds_the_grafana_secrets():
    holders = [name for name, step in steps().items()
               if any("GRAFANA_CLOUD" in str(v) for v in (step.get("env") or {}).values())]
    assert holders == [STEP]


def test_the_step_env_holds_exactly_the_four_secrets():
    step = steps()[STEP]
    assert list(step["env"]) == NAMES
    for name, value in step["env"].items():
        assert str(value) == _secret_expr(name), name
    assert "${{" not in step["run"]
    assert "if" not in step  # both branches


def test_the_step_runs_after_the_gateway_env_files_and_right_before_deploy():
    order = list(steps())
    assert order.index(STEP) + 1 == order.index("deploy")
    assert order.index("write env file for main") < order.index(STEP)


def test_the_deploy_step_copies_the_file_in_after_the_swap_and_before_compose():
    run = steps()["deploy"]["run"]
    copy = run.index(f'cat "$RUNNER_TEMP/{TEMP_NAME}" > .env')
    assert run.index("mv swarm_connect.new swarm_connect") < run.index("cd swarm_connect\n") < copy
    assert run.index("touch .env && chmod 600 .env") < copy
    assert copy < run.index("cat /opt/swarm_connect_host.env >> .env")
    assert copy < run.index("docker compose")


# --- what gets written ------------------------------------------------------------

@pytest.mark.parametrize("values", list(VALUE_SETS))
@pytest.mark.parametrize("with_host_env", [False, True])
def test_env_file_is_byte_identical_to_before(values, with_host_env, tmp_path):
    secrets = VALUE_SETS[values]
    host_env = HOST_ENV if with_host_env else None
    proc, temp_file = run_compose_env_step(secrets, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == "" and proc.stderr == ""
    proc, env_file = run_deploy_env_lines(secrets, tmp_path, host_env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert env_file.read_bytes() == old_env_file(secrets, tmp_path, host_env)


def test_an_empty_secret_is_written_as_an_empty_value(tmp_path):
    proc, temp_file = run_compose_env_step({}, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert temp_file.read_text() == "".join(f"{n}=\n" for n in NAMES)


AWKWARD = ["$HOME", "`touch {m}`", "$(touch {m})", "a\\nb", "it's", 'say "hi"',
           " lead and trail ", "k=v=w", "# not a comment", "${GRAFANA_CLOUD_API_TOKEN}", "*", "~"]


@pytest.mark.parametrize("sample", AWKWARD)
@pytest.mark.parametrize("target", NAMES)
def test_shell_syntax_in_a_value_is_written_literally(sample, target, tmp_path):
    marker = tmp_path / "MARKER"
    value = sample.replace("{m}", str(marker))
    secrets = dict(PLAIN, **{target: value})
    proc, temp_file = run_compose_env_step(secrets, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc, env_file = run_deploy_env_lines(secrets, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    expected = "".join(f"{n}={secrets[n]}\n" for n in NAMES) + "COMPOSE_PROJECT_NAME=swarm_connect\n"
    assert env_file.read_text() == expected
    assert not marker.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_both_files_are_owner_only(existing, tmp_path):
    temp = tmp_path / "runner_temp"
    checkout = tmp_path / "opt" / "swarm_connect"
    checkout.mkdir(parents=True)
    temp.mkdir()
    if existing:
        for path in (temp / TEMP_NAME, checkout / ".env"):
            path.write_text("OLD=1\n")
            path.chmod(0o644)
    proc, temp_file = run_compose_env_step(PLAIN, tmp_path)
    assert proc.returncode == 0, proc.stderr
    proc, env_file = run_deploy_env_lines(PLAIN, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert stat.S_IMODE(temp_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


# --- refused values -----------------------------------------------------------------

INJECTED = "INJECTED_BY_TEST=1"


def _error(name):
    return (f"::error title=Invalid deploy setting::{name} contains a newline or another "
            f"control character. Fix the GitHub secret {name} and re-run the deploy; "
            "nothing was deployed.")


@pytest.mark.parametrize("bad", [f"x\n{INJECTED}", f"x\r\n{INJECTED}", f"x\r{INJECTED}",
                                 f"x\t{INJECTED}", "x\n", f"\n{INJECTED}\n",
                                 "x\n$(touch {m})", "x\n`touch {m}`"])
@pytest.mark.parametrize("target", NAMES)
def test_a_control_character_fails_the_step_and_writes_nothing(bad, target, tmp_path):
    marker = tmp_path / "MARKER"
    secrets = dict(PLAIN, **{target: bad.replace("{m}", str(marker))})
    proc, temp_file = run_compose_env_step(secrets, tmp_path)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    assert not temp_file.exists()
    assert not marker.exists()
    assert INJECTED not in out
    assert proc.stdout.splitlines() == [_error(target)], out
    assert proc.stderr == "", out


def test_every_bad_secret_is_named(tmp_path):
    secrets = dict(PLAIN, GRAFANA_CLOUD_API_TOKEN="a\nb", GRAFANA_CLOUD_LOKI_URL="c\rd")
    proc, _ = run_compose_env_step(secrets, tmp_path)
    assert proc.returncode != 0
    assert proc.stdout.splitlines() == [_error("GRAFANA_CLOUD_API_TOKEN"),
                                        _error("GRAFANA_CLOUD_LOKI_URL")]


@pytest.mark.parametrize("step_name", [STEP, "deploy"])
def test_both_steps_guard_against_an_unset_runner_temp(step_name):
    assert re.search(r'^: "\$\{RUNNER_TEMP:\?', steps()[step_name]["run"], re.M), step_name


def test_an_unset_runner_temp_fails_the_step(tmp_path):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for name, value in steps()[STEP]["env"].items():
        env[name] = _render(str(value), PLAIN)
    proc = _run(_render(steps()[STEP]["run"], PLAIN), env, tmp_path)
    assert proc.returncode != 0
    assert "RUNNER_TEMP" in proc.stderr
    assert PLAIN["GRAFANA_CLOUD_API_TOKEN"] not in proc.stdout + proc.stderr
