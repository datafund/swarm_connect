# app/core/log_text.py
"""Text from outside the gateway, made safe for one log line (#649).

The facilitator controls some of what the x402 code logs: its invalidReason,
errorReason and payer, and the text of a ValidationError raised on its answer
(pydantic quotes the input). Logged as it came, a CR or LF in it starts a new
log line that looks like the gateway's own, bidi controls reorder what an
operator reads, and a 20,000-character value fills the log.

one_line() makes such a value one short line of printable ASCII. Log lines
cut it at LOG_TEXT_LIMIT. The x402 audit records use audit_text(), the same
escaping with a longer cut (#741), so a reconciliation still has a long
facilitator error while one record cannot grow without bound.
"""

# The longest escaped value written to a log line, before the cut marker.
LOG_TEXT_LIMIT = 200
# The same for facilitator text in an x402 audit record (#741).
AUDIT_TEXT_LIMIT = 2000

_SHORT_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _escape(ch: str, quote: bool) -> str:
    if ch in _SHORT_ESCAPES:
        return _SHORT_ESCAPES[ch]
    if quote and ch == "'":
        return "\\'"
    code = ord(ch)
    if 0x20 <= code < 0x7F:
        return ch
    if code <= 0xFF:
        return f"\\x{code:02x}"
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def one_line(value, limit: int = LOG_TEXT_LIMIT, quote: bool = False) -> str:
    """`value` as one line of printable ASCII, at most `limit` characters of it.

    str() of the value, with backslash, CR, LF and tab escaped as \\\\, \\r,
    \\n and \\t, and every other character outside printable ASCII
    (U+0020-U+007E) as \\xNN, \\uNNNN or \\UNNNNNNNN. That is ascii()'s
    escaping, not repr()'s: printable non-ASCII such as an accented letter
    is escaped too (\\xe9), which repr() would leave as it is. Bidi
    controls and other invisible characters are always escaped. A value
    longer than `limit` once escaped is cut before the escape that would
    cross it, never inside one, and ends with " ...[N more characters]", N
    counting the original characters left out.

    quote=True wraps the result in single quotes, always, and escapes the
    single quote as \\'. For text without an apostrophe or non-ASCII this
    is what !r printed; repr() differs for the rest (it switches to double
    quotes around an apostrophe and keeps printable non-ASCII).

    Raises nothing for a str (a str subclass is read as a plain str copy,
    so its own methods are never called) and nothing for any other value
    whose str() raises an Exception: that is shown as
    "<type that cannot be shown>". A BaseException from str() (for example
    KeyboardInterrupt) passes through on purpose.
    """
    try:
        text = value if isinstance(value, str) else str(value)
    except Exception:
        text = f"<{type(value).__name__} that cannot be shown>"
    # A plain str copy: a subclass's own __iter__, __len__ or __getitem__ are
    # not used below. str() may itself return a str subclass.
    text = str.__str__(text)
    out = []
    used = 0
    for index, ch in enumerate(text):
        piece = _escape(ch, quote)
        if used + len(piece) > limit:
            out.append(f" ...[{len(text) - index} more characters]")
            break
        out.append(piece)
        used += len(piece)
    result = "".join(out)
    return f"'{result}'" if quote else result


def audit_text(value) -> str:
    """Facilitator text as an x402 audit record stores it (#741):
    one_line(value, limit=AUDIT_TEXT_LIMIT), unquoted. A machine code such as
    insufficient_funds is unchanged; CR/LF and other control or non-ASCII
    characters are escaped, and a value longer than 2000 characters once
    escaped is cut with " ...[N more characters]"."""
    return one_line(value, limit=AUDIT_TEXT_LIMIT)
