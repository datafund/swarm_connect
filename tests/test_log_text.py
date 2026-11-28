"""one_line(): outside text as one short line of printable ASCII (#649)."""
import pytest

from app.core.log_text import LOG_TEXT_LIMIT, one_line

BIDI = "‪‫‬‭‮⁦⁧⁨⁩‎‏"


def _printable_one_line(text):
    return all(0x20 <= ord(c) < 0x7F for c in text)


def test_limit_is_200():
    assert LOG_TEXT_LIMIT == 200


def test_plain_ascii_is_unchanged():
    assert one_line("insufficient_funds") == "insufficient_funds"
    assert one_line("insufficient_funds", quote=True) == "'insufficient_funds'"


def test_quote_matches_repr_for_plain_text():
    for text in ("insufficient_funds", "0x" + "a1" * 20, "a b\nc\td\\e"):
        assert one_line(text, quote=True) == repr(text)


@pytest.mark.parametrize("text, escaped", [
    ("a\r\nINFO:x402: forged", "a\\r\\nINFO:x402: forged"),
    ("tab\there", "tab\\there"),
    ("back\\slash", "back\\\\slash"),
    ("nul\x00esc\x1bdel\x7f", "nul\\x00esc\\x1bdel\\x7f"),
    ("é", "e\\u0301"),
    ("é", "\\xe9"),
    ("\U0001f600", "\\U0001f600"),
    ("  \x85", "\\u2028\\u2029\\x85"),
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
    out = one_line("A" * 195 + "‮" * 3)        # ‮ is 6 characters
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
