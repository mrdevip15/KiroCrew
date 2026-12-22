"""PowerShell's ``$env:`` drive: where a quoted value set on it ends, and how far its mask runs.

:mod:`.known_key` reads a quoted value after the drive's ``=``
(:func:`.known_key._quoted_on_the_env_drive`) with :func:`_drive_value`; the rest of this module
serves it. A value PowerShell closes is masked between its quotes; one whose close is not read is
masked to the end of its line or of the string it sits in (:func:`_in_string`).
"""

from __future__ import annotations

from kiro_crew.default_ignorable import DEFAULT_IGNORABLE

from .charsets import KEY_CHARS, KEY_MAX, ascii_lower
from .headers import _HOLD_MAX
from .known_key import (
    LITERAL_MAX,
    LITERAL_MIN,
    _closes,
    _More,
    _one_scoped_variable,
    _quoted_on_the_env_drive,
    _Reader,
    _value_after_sep,
)
from .model import PLAN_TAGS, TAIL_LINE

# What a plain literal on the ``$env:`` drive holds none of: a quote (also one of the curly
# quotes PowerShell reads as one), a backtick, a backslash or a line end (:func:`_plain_close`).
_DRIVE_STOPS = frozenset("'\"`\\\u2018\u2019\u201a\u201b\u201c\u201d\u201e\r\n")
# What a flat subexpression ``$( ... )`` on the drive holds none of: a quote, a backtick, a
# ``$``, a bracket or a line end (:func:`_one_subexpression`).
_FLAT_STOPS = (_DRIVE_STOPS - {"\\"}) | frozenset("$()[]{}")
# PowerShell's two quote families, single and double: the quotes that end a string a drive
# value opens with a quote of the family (as written, curly, or full-width, which the CJK pass
# reads as one), any two of which in a row are one quote written doubled (:func:`_plain_close`).
_SINGLE_CLOSERS = frozenset("'\u2018\u2019\u201a\u201b\uff07")
_DOUBLE_CLOSERS = frozenset('"\u201c\u201d\u201e\uff02')
# The quotes PowerShell itself reads as one family, which the readings of a value that is no
# plain literal close it with (:func:`_literal_end`): no full-width quote, which PowerShell
# reads as a character of the string and only the CJK pass folds onto a quote.
_PS_SINGLE = _SINGLE_CLOSERS - {"\uff07"}
_PS_DOUBLE = _DOUBLE_CLOSERS - {"\uff02"}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _quote_of(rd: _Reader, j: int, family: frozenset[str], in_json: bool) -> bool:
    """Whether a quote of *family* starts at *j*, as written or JSON-escaped (``\\"``, or a
    ``\\u`` escape such as ``\\u2019``, which ``json.dumps`` writes for a curly quote); in a
    JSON string (*in_json*), a ``"`` as written ends that string, so it is none."""
    if (ch := rd.raw(j)) != "\\":
        return ch in family and not (in_json and ch == '"')
    ch, w = _decoded(rd, j)
    return ch in family and (w == 6 or ch == '"')


def _plain_close(rd: _Reader, cs: int, closer: str) -> bool:
    """Whether the drive value from *cs* is one plain literal of at most :data:`LITERAL_MAX`
    characters: no quote, backtick or backslash (:data:`_DRIVE_STOPS`) before its *closer* on its
    line, and no quote of the *closer*'s family right after it (``''``, ``'’``, ``""``, ``"”``, as
    written or JSON-escaped, :func:`_quote_of`), which PowerShell reads as one quote written
    doubled; or one the end of the text cuts before any of them or inside a ``\\"`` *closer* (a
    streamed piece cut there), which is read as any quoted value too."""
    e = cs
    while e - cs < LITERAL_MAX and (ch := rd.at(e)) and ch not in _DRIVE_STOPS:
        e += 1
    if e - cs < LITERAL_MAX and (
        not rd.at(e) or (closer == '\\"' and rd.at(e) == "\\" and not rd.at(e + 1))
    ):
        return True
    if not _closes(rd, e, closer):
        return False
    family = _SINGLE_CLOSERS if closer[-1] in _SINGLE_CLOSERS else _DOUBLE_CLOSERS
    return not _quote_of(rd, e + len(closer), family, in_json=closer == '\\"')


def _one_subexpression(rd: _Reader, cs: int, closer: str) -> bool:
    """Whether the double-quoted drive value from *cs* is one flat subexpression
    (``"$(Get-Secret -Name OpenAI -AsPlainText)"``), which names a command, not a value: ``$(``,
    at most :data:`LITERAL_MAX` characters with none of :data:`_FLAT_STOPS`, then ``)`` and
    *closer*, read as :func:`_plain_close` reads it; or one the end of the text cuts inside it."""
    if closer[-1] != '"' or rd.raw(cs) != "$" or rd.raw(cs + 1) != "(":
        return False
    e = cs + 2
    while e - cs < LITERAL_MAX and (ch := rd.at(e)) and ch not in _FLAT_STOPS:
        e += 1
    if e - cs >= LITERAL_MAX or (rd.at(e) and rd.raw(e) != ")"):
        return False
    return not rd.at(e) or (rd.raw(e + 1) in ("", closer[0]) and _plain_close(rd, e + 1, closer))


_LINE_ENDS = ("", "\n", "\r")
# How a reading takes a drive value's characters (:func:`_char`): as written, folded (the CJK
# pass), backslash-escaped, JSON-decoded, or JSON-decoded and backslash-escaped.
_AS_WRITTEN, _FOLDED, _ESCAPED, _JSON_DECODED, _JSON_ESCAPED = range(5)


def _decoded(rd: _Reader, j: int) -> tuple[str, int]:
    """The JSON-decoded character at *j* and how many characters it spans: ``\\uXXXX`` one, a
    backslash and the character after it that character (not before a line end), and a ``"`` as
    written, which ends the JSON string, none (``""``), so the line ends there too."""
    ch = rd.raw(j)
    if ch == '"':
        return "", 1
    if ch != "\\" or (nxt := rd.raw(j + 1)) in _LINE_ENDS:
        return ch, 1
    code = "".join(rd.raw(j + k) for k in range(2, 6)) if nxt == "u" else ""
    if len(code) == 4 and all(c in _HEX_DIGITS for c in code):
        return chr(int(code, 16)), 6
    return nxt, 2


def _char(rd: _Reader, j: int, how: int) -> tuple[str, int]:
    """The character a reading (:data:`_AS_WRITTEN` and the others) takes at *j*, and how
    many characters of the text it spans; escaped, a backslash and the character after it
    are no quote (a blank)."""
    if how == _FOLDED:
        return rd.at(j), 1
    if how < _JSON_DECODED:
        ch = rd.raw(j)
        if how == _ESCAPED and ch == "\\" and rd.raw(j + 1) not in _LINE_ENDS:
            return " ", 2
        return ch, 1
    ch, w = _decoded(rd, j)
    if how == _JSON_ESCAPED and ch == "\\" and (nxt := _decoded(rd, j + w))[0]:
        return " ", w + nxt[1]
    return ch, w


def _reading_close(
    rd: _Reader, cs: int, quotes: frozenset[str], double: bool, how: int
) -> tuple[int, bool] | None:
    """How far one reading of the drive value from *cs* takes it (:func:`_char`), and whether
    it closes there: at the first of *quotes* that is not one of two in a row, which PowerShell
    reads as one quote written doubled; in a *double* quoted value a backtick escapes the character
    after it and a flat ``$( ... )`` (none of :data:`_FLAT_STOPS` inside) is read to its ``)``. One
    that does not close runs to where its line, or in a decoded reading the JSON string, ends.
    None past :data:`LITERAL_MAX` characters, or at any other ``$(``, which is not read."""
    i = cs
    while i - cs <= LITERAL_MAX:
        ch, w = _char(rd, i, how)
        if ch in _LINE_ENDS:
            return i, False
        if ch in quotes:
            nxt, nw = _char(rd, i + w, how)
            if nxt not in quotes:
                return i, True
            w += nw
        elif double and ch == "`":
            nxt, nw = _char(rd, i + w, how)
            if nxt in _LINE_ENDS:
                return i + w, False
            w += nw
        elif double and ch == "$" and (paren := _char(rd, i + w, how))[0] == "(":
            w += paren[1]
            while (sub := _char(rd, i + w, how))[0] not in _FLAT_STOPS and sub[0]:
                if i + w - cs > LITERAL_MAX:
                    return None
                w += sub[1]
            if sub[0] != ")":
                return None
            w += sub[1]
        i += w
    return None


def _drive_at(rd: _Reader, i: int) -> int | None:
    """Where the value opens of another ``$env:`` assignment of a quoted value, whatever its
    name, that starts at *i*, with any blanks or none around its ``=``
    (:func:`_quoted_on_the_env_drive`); else None."""
    if ascii_lower("".join(rd.at(i + n) for n in range(5))) != "$env:":
        return None
    k = i + 5
    while (ch := rd.at(k)) and ch in KEY_CHARS and k - i <= KEY_MAX + 5:
        k += 1
    j = rd.blanks(k, escaped_tab=True, hold=True) if k > i + 5 else None
    if j is None or rd.at(j) != "=":
        return None
    j = rd.blanks(j + 1, escaped_tab=True, hold=True)
    return j if j is not None and _quoted_on_the_env_drive(rd, i + 5, j) else None


def _in_string(rd: _Reader, vs: int) -> bool:
    """Whether the drive value opened at *vs* sits in a ``"`` string, as in JSON: opened by
    ``\\"``, or after a ``"`` that opens a string as JSON writes one (after ``:``, ``,``, ``[`` or
    ``{``, blanks between, or first on its line) and is the last ``"`` before it on its line that
    no odd run of backslashes escapes. A ``"`` after any other character opens none, so a quote in
    a sentence or an inch mark does not. When what decides it lies a stream's look-behind
    (``stream.CONTEXT``) or more before the value, as in a long JSON record on one line, the value
    counts as in a string, so a stream and the whole text read it alike and neither takes the
    record's delimiters. The line is read on from the last value's (``rd.quotes``), so a line of
    values costs its length."""
    from .stream import CONTEXT

    if rd.raw(vs) == "\\":
        return True

    def seen(p: int | None) -> bool:
        return p is not None and (p >= vs - CONTEXT if p >= 0 else vs < CONTEXT)

    pos, brk, nb, run, q, opens, why = rd.quotes
    if not 0 <= pos <= vs:
        pos = max(0, vs - CONTEXT)
        brk = nb = -1 if pos == 0 else None
        run, q, opens, why = 0, None, False, None
    while pos < vs:
        if (ch := rd.raw(pos)) in _LINE_ENDS:
            brk = nb = pos
            run, q, opens, why = 0, None, False, None
        elif ch in " \t":
            run = 0
        elif ch == '"' and run % 2 == 0:
            if run:
                opens, why = False, pos - run - 1
            else:
                opens = nb is not None and (nb == brk or rd.raw(nb) in ":,[{")
                why = nb
            q = nb = pos
            run = 0
        else:
            run = run + 1 if ch == "\\" else 0
            nb = pos
        pos += 1
    rd.quotes = (vs, brk, nb, run, q, opens, why)
    if q is not None:
        return opens if seen(why) else True
    return not seen(brk)


def _ends_string(rd: _Reader, e: int, in_str: bool) -> bool:
    """Whether a line ends at *e*, or (*in_str*, :func:`_in_string`) the string a drive value sits
    in: a ``"`` as written that blanks and then ``,``, ``}``, ``]``, ``:`` or a line end follow."""
    if (ch := rd.raw(e)) != '"' or not in_str:
        return ch in _LINE_ENDS
    j = rd.blanks(e + 1, hold=True)
    return j is not None and rd.raw(j) in (",", "}", "]", ":", *_LINE_ENDS)


def _string_end(rd: _Reader, i: int, until: int, in_str: bool) -> int:
    """*until*, or the first end of a line or string (:func:`_ends_string`) from *i* before it."""
    while i < until and not _ends_string(rd, i, in_str):
        i += 2 if rd.raw(i) == "\\" and rd.raw(i + 1) not in _LINE_ENDS else 1
    return min(i, until)


def _line_end(rd: _Reader, cs: int, unread: bool, in_str: bool) -> int:
    """Where the mask of a drive value from *cs* whose close is not read ends at least, in one
    forward scan: at the end of its line or string (:func:`_ends_string`; not at an escaped line
    break, which a PowerShell string runs on past), however far on, never between a backslash and
    the character after it, and never past the next ``$env:`` assignment of a quoted value
    (:func:`_drive_at`), so a line of them costs its length. With *unread* (a value a reading
    does not read to its end, which may hold any assignment), only one unread too stops it."""
    lead = _past_ignorable(rd, cs)
    e = cs
    while not _ends_string(rd, e, in_str):
        if (
            e > lead
            and rd.at(e) == "$"
            and (vs := _drive_at(rd, e)) is not None
            and (not unread or None in _reads(rd, vs))
        ):
            return e
        e += 2 if rd.raw(e) == "\\" and rd.raw(e + 1) not in _LINE_ENDS else 1
    return e


def _reads(rd: _Reader, vs: int) -> set[tuple[int, bool] | None]:
    """How far each reading of the drive value opened at *vs* takes it (:func:`_literal_end`)."""
    opener = '\\"' if rd.raw(vs) == "\\" else rd.raw(vs)
    cs = vs + len(opener)
    double = opener[-1] in _DOUBLE_CLOSERS
    ps = _PS_DOUBLE if double else _PS_SINGLE
    if opener == '\\"':
        readings = [(frozenset('"'), _JSON_ESCAPED), (ps, _JSON_DECODED)]
    else:
        readings = [(frozenset(opener), _ESCAPED if opener == '"' else _AS_WRITTEN)]
        if opener in ps:
            readings.append((ps, _AS_WRITTEN))
        if opener == "'":
            readings.append((ps, _JSON_DECODED))
        if rd.cjk:
            readings.append((ps, _FOLDED))
    return {_reading_close(rd, cs, quotes, double, how) for quotes, how in readings}


def _literal_end(rd: _Reader, cs: int, opener: str, in_str: bool) -> tuple[int, bool]:
    """Where the drive value from *cs*, opened by *opener* and no plain literal, ends, and whether
    that is where PowerShell closes it. It is read as PowerShell reads a string
    (:func:`_reading_close`) in each spelling the text may be in: its own quotes as written; the
    opening quote alone, so a curly quote inside it, or a quote after a backslash in double quotes,
    is read as written (a full-width quote is no quote but in the folded reading); JSON-decoded,
    after ``'`` or ``\\"`` (after ``\\"`` a decoded backslash also escapes the character after it);
    and folded, in the CJK pass. When every reading closes it at one quote it ends there, so the
    text after it stays; else, not closed, as far as the furthest reading takes it and at least to
    the ``$env:`` assignment that stops it (:func:`_line_end`), never past the end of its line or
    string (:func:`_string_end`), even where a reading runs further."""
    reads = _reads(rd, cs - len(opener))
    if len(reads) == 1 and (read := next(iter(reads))) and read[1]:
        return read[0], True
    floor = _line_end(rd, cs, None in reads, in_str)
    return _string_end(rd, floor, max([floor, *(r[0] for r in reads if r)]), in_str), False


def _past_ignorable(rd: _Reader, i: int) -> int:
    """Where the run of default-ignorable characters (``U+200B``) at *i* ends."""
    while (ch := rd.raw(i)) and ord(ch) in DEFAULT_IGNORABLE:
        i += 1
    return i


def _drive_value(rd: _Reader, vs: int, gate: str, key: str) -> tuple[int, int, str] | None:
    """The quoted value at *vs* set on the ``$env:`` drive. A plain literal, or one the end of the
    text cuts (:func:`_plain_close`), and one flat subexpression (:func:`_one_subexpression`) are
    read as any quoted value, and one double-quoted whole scoped variable such as ``"$env:OTHER"``,
    which PowerShell expands, is not read. For ``secret_literal`` any other value is masked from
    after its opening quote to where PowerShell closes it, or, not closed, as far as
    :func:`_literal_end` takes it, its start in ``rd.past_literal`` so its tag says the text after
    it is masked too: never past the end of its line or string but where it is read as any quoted
    value, never short of that. A stream holds it :data:`~.headers._HOLD_MAX` characters, then masks one
    whose end it has not read to the end of its line (``TAIL_LINE``). A placeholder, after any
    default-ignorable characters, and a value shorter than :data:`LITERAL_MIN` that does not close
    are read as any quoted value."""
    opener = '\\"' if rd.raw(vs) == "\\" else rd.raw(vs)
    cs = vs + len(opener)
    found = _value_after_sep(rd, vs, gate, key)
    if _plain_close(rd, cs, opener) or _one_subexpression(rd, cs, opener):
        if opener[-1] == '"' and _one_scoped_variable(rd, cs, opener):
            return None
        return found
    lead = _past_ignorable(rd, cs)
    if gate != "secret_literal" or any(rd.orig.startswith(tag, lead) for tag in PLAN_TAGS):
        return found
    tail, in_str = "", _in_string(rd, vs)
    try:
        end, closed = _literal_end(rd, cs, opener, in_str)
        if found and (far := _string_end(rd, cs, found[1], in_str)) > end:
            end, closed = far, False
    except _More:
        if rd.n - cs < _HOLD_MAX:
            raise
        end, closed, tail = rd.n, False, TAIL_LINE
    if end == cs or (not closed and end - cs < LITERAL_MIN):
        return found
    if not closed:
        rd.past_literal.add(cs)
    return cs, end, tail
