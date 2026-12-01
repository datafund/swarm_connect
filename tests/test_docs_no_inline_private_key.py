"""The x402 docs and samples do not tell users to type a wallet key on the
command line.

A key typed before a command is saved in the shell history file and can show
in terminal logs and screen recordings. The examples read the key at a hidden
prompt instead, and warn next to each example.
"""
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _tracked_markdown():
    """Every Markdown file git tracks, except test fixtures."""
    out = subprocess.run(["git", "ls-files", "-z", "*.md"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return [ROOT / name for name in out.split("\0")
            if name and not name.startswith("tests/fixtures/")]


# Every tracked Markdown file, and the client samples.
SAMPLES = [p for p in (ROOT / "docs" / "samples").iterdir()
           if p.is_file() and p.suffix in {".py", ".mjs", ".sh", ".js"}]
SCANNED = sorted(set(_tracked_markdown()) | set(SAMPLES))

# A key variable given a key value inline, such as `X402_PRIVATE_KEY=0x...`
# before a command or after `export`, with or without quotes or spaces.
INLINE_KEY = re.compile(r"\b[A-Z0-9_]*PRIVATE_KEY\s*=\s*[\"']?0[xX]")

# The files with a paid example, and the key variable each example reads.
KEY_EXAMPLES = {
    "docs/samples/x402_client.py": ["X402_PRIVATE_KEY"],
    "docs/samples/x402_client.mjs": ["X402_PRIVATE_KEY"],
    "docs/x402-client-integration.md": ["X402_PRIVATE_KEY"],
    "docs/x402-testing-guide.md": ["X402_PRIVATE_KEY", "TEST_WALLET_PRIVATE_KEY"],
}
WARNING = "Do not type the key on the command line"
SMALL_WALLET = "separate wallet with a small balance"


@pytest.mark.parametrize("line", [
    "X402_PRIVATE_KEY=0x...",
    "X402_PRIVATE_KEY=0XABC",
    'export X402_PRIVATE_KEY="0x..."',
    "export GNOSIS_PRIVATE_KEY='0XABC'",
    "TEST_WALLET_PRIVATE_KEY = 0x...",
])
def test_the_pattern_flags_every_inline_key_spelling(line):
    assert INLINE_KEY.search(line)


def test_the_scan_covers_the_x402_files():
    scanned = {p.relative_to(ROOT).as_posix() for p in SCANNED}
    assert set(KEY_EXAMPLES) <= scanned


@pytest.mark.parametrize("path", SCANNED, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_inline_private_key(path):
    lines = [
        f"{n}: {line.strip()}"
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if INLINE_KEY.search(line)
    ]
    assert not lines, f"key set on the command line in {path.name}: {lines}"


@pytest.mark.parametrize("name", sorted(KEY_EXAMPLES))
def test_key_examples_read_the_key_at_a_prompt(name):
    variables = KEY_EXAMPLES[name]
    examples = len(variables)
    text = (ROOT / name).read_text()
    # Comment markers and line breaks vary between Markdown, Python and JS.
    flat = " ".join(re.sub(r"^\s*(#|//)\s?", "", line) for line in text.splitlines())
    flat = re.sub(r"\s+", " ", flat)
    for var in variables:
        assert f"read -rs {var} && export {var}" in text, var
    assert flat.count(WARNING) >= examples
    assert flat.count(SMALL_WALLET) >= examples
