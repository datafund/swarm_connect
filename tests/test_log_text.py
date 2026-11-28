"""one_line(): outside text as one short line of printable ASCII (#649)."""
import pytest

from app.core.log_text import LOG_TEXT_LIMIT, one_line

BIDI = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f"


def _printable_one_line(text):
    return all(0x20 <= ord(c) < 0x7F for c in text)


def test_limit_is_200():
    assert LOG_TEXT_LIMIT == 200


def test_plain_ascii_is_unchanged():
    assert one_line("insufficient_funds") == "insufficient_funds"
    assert one_line("insufficient_funds", quote=True) == "'insufficient_funds'"


def _ascii_rule(text):
    """The documented rule: ascii()'s escapes inside single quotes, with the
    apostrophe escaped too (ascii() would switch to double quotes)."""
    inner = ascii(text)[1:-1]
    if ascii(text)[0] == '"':          # ascii() chose double quotes: text has an apostrophe
        inner = inner.replace("'", "\\'")
    return "'" + inner + "'"


@pytest.mark.parametrize("text", [
    "insufficient_funds", "0x" + "a1" * 20, "a b\nc\td\\e", "nul\x00del\x7f",
    "it's", "it's \"quoted\"", "\"only double\"", "caf\u00e9", "\u202egnp.exe", "\U0001f600",
    "e\u0301", "\u2028x\u2029", "\x85\xa0",
])
def test_quote_follows_the_ascii_rule(text):
    assert one_line(text, quote=True) == _ascii_rule(text)


def test_quote_matches_repr_only_for_ascii_without_an_apostrophe():
    import random
    rng = random.Random(649)
    for _ in range(20_000):
        text = "".join(chr(rng.randrange(0, 128)) for _ in range(rng.randrange(0, 20)))
        assert one_line(text, quote=True) == _ascii_rule(text)
        if "'" not in text:
            assert one_line(text, quote=True) == repr(text), text
    # Where repr differs: an apostrophe (repr switches to double quotes) and
    # printable non-ASCII (repr keeps it).
    assert repr("it's") == '"it\'s"' and one_line("it's", quote=True) == "'it\\'s'"
    assert repr("caf\u00e9") == "'caf\u00e9'" and one_line("caf\u00e9", quote=True) == "'caf\\xe9'"


@pytest.mark.parametrize("text, escaped", [
    ("a\r\nINFO:x402: forged", "a\\r\\nINFO:x402: forged"),
    ("tab\there", "tab\\there"),
    ("back\\slash", "back\\\\slash"),
    ("nul\x00esc\x1bdel\x7f", "nul\\x00esc\\x1bdel\\x7f"),
    ("e\u0301", "e\\u0301"),
    ("\u00e9", "\\xe9"),
    ("\U0001f600", "\\U0001f600"),
    ("\u2028\u2029\x85", "\\u2028\\u2029\\x85"),
])
def test_control_and_non_ascii_are_escaped(text, escaped):
    assert one_line(text) == escaped


def test_bidi_controls_are_escaped():
    out = one_line("abc" + BIDI + "exe.pdf")
    assert not any(c in out for c in BIDI)
    assert "\\u202e" in out and "\\u2066" in out
    assert _printable_one_line(out)


def test_single_quote_is_escaped_only_when_quoted():
    assert one_line("it's") == "it's"
    assert one_line("it's", quote=True) == "'it\\'s'"


def test_twenty_thousand_characters_are_cut():
    out = one_line("A" * 20_000)
    assert out == "A" * 200 + " ...[19800 more characters]"


def test_exactly_the_limit_is_not_cut():
    assert one_line("A" * 200) == "A" * 200
    assert one_line("A" * 201) == "A" * 200 + " ...[1 more characters]"


def test_cut_never_splits_an_escape():
    out = one_line("A" * 198 + "\n" + "B")          # \n would end at 200: fits
    assert out == "A" * 198 + "\\n" + " ...[1 more characters]"
    out = one_line("A" * 199 + "\n")                # \n would end at 201: cut before it
    assert out == "A" * 199 + " ...[1 more characters]"
    out = one_line("A" * 195 + "\u202e" * 3)        # \u202e is 6 characters
    assert out == "A" * 195 + " ...[3 more characters]"


def test_escaped_length_is_bounded():
    for text in ("\n" * 20_000, BIDI * 3000, "\U0001f600" * 5000, "x\r\n" * 9000):
        out = one_line(text)
        body, _, _ = out.partition(" ...[")
        assert len(body) <= LOG_TEXT_LIMIT
        assert _printable_one_line(out)


def test_custom_limit():
    assert one_line("abcdef", limit=3) == "abc ...[3 more characters]"


def test_quoted_cut_stays_inside_the_quotes():
    out = one_line("A" * 300, quote=True)
    assert out == "'" + "A" * 200 + " ...[100 more characters]'"


@pytest.mark.parametrize("value, expected", [
    (None, "None"), (42, "42"), (["a\nb"], "['a\\\\nb']"), (b"\n", "b'\\\\n'"),
])
def test_non_str_values_use_str(value, expected):
    assert one_line(value) == expected


def test_never_raises_on_a_broken_str():
    class Broken:
        def __str__(self):
            raise RuntimeError("no")

    assert one_line(Broken()) == "<Broken that cannot be shown>"


def test_str_subclass_is_read_as_text():
    class Sub(str):
        pass

    assert one_line(Sub("a\nb")) == "a\\nb"


def test_str_subclass_overrides_are_never_called():
    class Hostile(str):
        def __iter__(self):
            raise RuntimeError("iter")

        def __len__(self):
            raise RuntimeError("len")

        def __getitem__(self, i):
            raise RuntimeError("getitem")

        def __str__(self):
            raise RuntimeError("str")

    assert one_line(Hostile("a\nb" + "x" * 300)) == "a\\nb" + "x" * 196 + " ...[104 more characters]"
    assert one_line(Hostile("ok"), quote=True) == "'ok'"


def test_str_returning_a_hostile_subclass_is_read_as_text():
    class Hostile(str):
        def __iter__(self):
            raise RuntimeError("iter")

    class Value:
        def __str__(self):
            return Hostile("v\r\n")

    assert one_line(Value()) == "v\\r\\n"


def test_a_base_exception_from_str_passes_through():
    class Interrupting:
        def __str__(self):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        one_line(Interrupting())
