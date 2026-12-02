"""The post-deploy diagnostics step prints key names, not values (#515).

It used to print the first 20 lines of the gateway env file, leaving out only
lines matching PRIVATE_KEY|SECRET|TOKEN. Repository variables are not masked,
so the public Actions log showed the pay-to address, the facilitator URL and
other settings, and any future sensitive setting with another name would have
been printed too. Now every key is listed as set or empty, and only the keys
on an explicit allowlist show their value, and only when that value is short
and plain.
"""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from tests.deploy_env_steps import BASH, ENV_STEPS, run_step, steps, written_names

STEP = "post-deploy diagnostics"
HEADING = "=== Env file: key names, values hidden except an allowlist (#515) ==="

# Non-identifying switches and enums. Everything else shows only (set)/(empty).
ALLOWED = {
    "GATEWAY_ENVIRONMENT", "X402_ENABLED", "X402_NETWORK", "X402_PROTOCOL_VERSIONS",
    "X402_FREE_TIER_ENABLED", "X402_ALLOW_TESTNET_PAID_BYPASS", "STAMP_POOL_ENABLED",
    "STAMP_PURCHASE_FOR_OTHERS_ENABLED", "NOTARY_ENABLED", "CHUNK_UPLOAD_ENABLED",
    "RATE_LIMIT_ENABLED", "METRICS_ENABLED",
}
SAFE_VALUE = re.compile(r"[A-Za-z0-9._,-]{1,40}")
BRANCHES = {"dev": "write env file for dev", "main": "write env file for main"}


def _stub_bin(tmp_path):
    """docker, curl and sleep that do nothing, so only the env-file part prints."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("docker", "curl", "sleep"):
        path = bin_dir / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def run_diagnostics(branch, tmp_path):
    opt = tmp_path / "opt"
    opt.mkdir(exist_ok=True)
    env = {"PATH": f"{_stub_bin(tmp_path)}:{os.environ.get('PATH', '/usr/bin:/bin')}",
           "GITHUB_REF_NAME": branch}
    script = steps()[STEP]["run"].replace("/opt/", f"{opt}/")
    path = tmp_path / "diagnostics.sh"
    path.write_text(script)
    return subprocess.run([BASH, "-e", str(path)], env=env, capture_output=True,
                          text=True, timeout=30)


def env_file_path(branch, tmp_path):
    return tmp_path / "opt" / Path(ENV_STEPS[BRANCHES[branch]][0]).name


def env_section(stdout):
    lines = stdout.splitlines()
    assert HEADING in lines, stdout
    return lines[lines.index(HEADING) + 1:]


def expected_section(env_text):
    """What the step should print for an env file of well-formed lines."""
    out, keys, empty = [], 0, 0
    for line in env_text.splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        keys += 1
        if not value:
            empty += 1
            out.append(f"{key} (empty)")
        elif key in ALLOWED and SAFE_VALUE.fullmatch(value):
            out.append(f"{key}={value}")
        else:
            out.append(f"{key} (set)")
    return out + [f"{keys} keys, {empty} empty"]


def _distinct_values(step_name):
    """A distinct plain value per setting, every few left empty."""
    names = written_names(steps()[step_name])
    return {name: ("" if i % 7 == 3 else f"pv{i:03d}q") for i, name in enumerate(names)}


@pytest.mark.parametrize("branch", list(BRANCHES))
@pytest.mark.parametrize("values", ["distinct", "unset"])
def test_only_allowlisted_values_are_printed(branch, values, tmp_path):
    step_name = BRANCHES[branch]
    variables = _distinct_values(step_name) if values == "distinct" else {}
    proc, env_file = run_step(steps()[step_name], variables, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert env_file == env_file_path(branch, tmp_path)
    env_text = env_file.read_text()

    proc = run_diagnostics(branch, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert env_section(proc.stdout) == expected_section(env_text)

    # Belt and braces: no value of a key off the allowlist appears anywhere.
    # (Only the distinct pvNNNq values: defaults such as "1" occur in other text.)
    for line in env_text.splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            if re.fullmatch(r"pv\d{3}q", value) and key not in ALLOWED:
                assert value not in proc.stdout, key
    # And every key name is listed.
    for name in written_names(steps()[step_name]):
        assert re.search(rf"^{name}( \((set|empty)\)|=)", proc.stdout, re.M), name


def test_allowlisted_keys_with_unsafe_values_show_as_set(tmp_path):
    opt = tmp_path / "opt"
    opt.mkdir()
    long_value = "a" * 41
    (opt / "swarm_connect_dev.env").write_text(
        "X402_NETWORK=https://facilitator.example/x\n"
        "X402_ENABLED=::warning::injected\n"
        f"STAMP_POOL_ENABLED={long_value}\n"
        "METRICS_ENABLED=true false\n"
        "NOTARY_ENABLED=$(id)\n"
        "X402_PROTOCOL_VERSIONS=1,2\n"
        "GATEWAY_ENVIRONMENT=development\n"
    )
    proc = run_diagnostics("dev", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert env_section(proc.stdout) == [
        "X402_NETWORK (set)", "X402_ENABLED (set)", "STAMP_POOL_ENABLED (set)",
        "METRICS_ENABLED (set)", "NOTARY_ENABLED (set)", "X402_PROTOCOL_VERSIONS=1,2",
        "GATEWAY_ENVIRONMENT=development", "7 keys, 0 empty",
    ]
    for leaked in ("facilitator.example", "::warning::", long_value, "true false", "$(id)"):
        assert leaked not in proc.stdout


def test_malformed_lines_are_named_by_number_only(tmp_path):
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "swarm_connect.env").write_text(
        "# a comment with SECRET-COMMENT\n"
        "\n"
        "continuation-of-SECRET-ONE\n"
        "lower_key=SECRET-TWO\n"
        "=SECRET-THREE\n"
        "1BAD=SECRET-FOUR\n"
        "BAD-KEY=SECRET-FIVE\n"
        "X402_PAY_TO_ADDRESS=SECRET-SIX\n"
        "TERMS_URL=\n"
        "X402_ENABLED=true"  # no final newline
    )
    proc = run_diagnostics("main", tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert env_section(proc.stdout) == [
        "line 3: not NAME=value (not shown)",
        "line 4: not NAME=value (not shown)",
        "line 5: not NAME=value (not shown)",
        "line 6: not NAME=value (not shown)",
        "line 7: not NAME=value (not shown)",
        "X402_PAY_TO_ADDRESS (set)",
        "TERMS_URL (empty)",
        "X402_ENABLED=true",
        "3 keys, 1 empty",
    ]
    assert "SECRET-" not in proc.stdout


@pytest.mark.parametrize("branch", list(BRANCHES))
def test_a_missing_env_file_is_reported_and_the_step_passes(branch, tmp_path):
    proc = run_diagnostics(branch, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert env_section(proc.stdout) == ["Env file not found or not readable"]


def test_the_allowlist_names_settings_the_deploy_writes():
    written = set()
    for step_name in BRANCHES.values():
        written.update(written_names(steps()[step_name]))
    assert ALLOWED - written == {"GATEWAY_ENVIRONMENT"}  # a fixed line in both lists
    assert "X402_PROTOCOL_VERSIONS" in ALLOWED


def test_no_denylist_dump_of_the_env_file_is_left():
    run = steps()[STEP]["run"]
    assert "grep -vE" not in run
    assert not re.search(r"cat \"?\$ENV_FILE", run)
    assert "head -20" not in run
