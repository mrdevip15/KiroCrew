"""Whether what a voice provider is about to say is the sentence core asked for.

:func:`says` is rule 2 of the duplex voice contract: a speech-to-speech backend may
read the agent's sentence, and only that. The sentence is turned into the ways it can
be read aloud, one token after another, and the provider's text must be one of them from
its first token to its last.

- A short fixed list of sentence punctuation says nothing (:func:`_silent`). Every other
  sign must come back, as itself or as its known spoken word, whatever spaces are around.
- A token right after a number compares with its case, for it may be a unit.
- A number may be spoken, in the forms two public models were measured to use, in English.

Anything else is no match, and the sentence then goes to the text-to-speech provider.
Pure, with no regex and no state.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen"
).split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
_NUMBER_WORDS = frozenset({*_ONES, *_TENS[2:], "hundred", "thousand", "million", "billion"})
#: What a sign is said as.
_SIGN_WORDS = {".": ("dot", "point"), "/": ("slash",), "%": ("percent",), "~": ("home directory",)}

_END_MARKS = ".,?!;:\u2026"
_QUOTES = "\"'\u201c\u201d\u2018\u2019\u00ab\u00bb"
_BRACKETS = "()[]{}"
#: Marks of scripts that put no space after them.
_CJK_MARKS = "\u3001\u3002\u300c\u300d\u300e\u300f\uff01\uff08\uff09\uff0c\uff1a\uff1b\uff1f"
#: After a mark these make it part of an operator: "x! = 0".
_OPERATORS = "=<>+*/^|&"
_PLAIN = str.maketrans({"\u2019": "'", "\u2212": "-", "\u2010": "-", "\u2011": "-"})
_RAISED = frozenset({"<sup", "<sub", "<fra"})

_Form = tuple[str, ...]


@dataclass
class _Token:
    """A word, a run of digits or one sign. ``before`` and ``after`` are the characters right
    beside it, ``""`` for a space."""

    text: str
    kind: str
    before: str = ""
    after: str = ""


def says(sentence: str, spoken: str) -> bool:
    """Whether *spoken* reads *sentence* aloud, whole and with nothing added."""
    if any(unicodedata.decomposition(ch)[:4] in _RAISED for ch in sentence + spoken):
        return False  # "10\u2075" would read as "105"
    tokens = _tokens(sentence)
    written = tuple(token.text for token in _tokens(spoken))
    heard = tuple(text.casefold() for text in written)
    at = {0} if tokens and heard else set()
    i, unit = 0, False
    while i < len(tokens):
        token = tokens[i]
        forms, used = _forms(tokens, i)
        # A word may be a unit after a number, and after a sign that follows one: "5 MB/s".
        exact = unit and token.kind == "a"
        said = written if exact else heard
        if exact:
            forms = {(token.text,)}
        after = {n + len(form) for n in at for form in forms if said[n : n + len(form)] == form}
        if token.kind == "a" and not exact and _is_code(token):
            after |= _pieces(heard, at, token.text.casefold())
        i += used
        signs = token.kind == "s" or (exact and i < len(tokens) and tokens[i].kind == "s")
        number = tokens[i - 1].kind == "d" or token.text.casefold() in _NUMBER_WORDS
        unit, at = number or (unit and signs), after
    return len(heard) in at


def _silent(text: str, i: int) -> bool:
    """All that says nothing: a mark at a word's end, a quote, a bracket, and a hyphen between
    two letters."""
    ch, before, after = text[i], text[i - 1 : i] if i else "", text[i + 1 : i + 2]
    if ch in _CJK_MARKS or ch in _BRACKETS:
        return True
    if ch in _QUOTES:
        return not before.isdigit()  # 5" is five inches
    if ch in _END_MARKS:
        rest = text[i + 1 :].lstrip(_END_MARKS + _QUOTES + _BRACKETS)
        return (
            bool(before.strip())
            and (not rest or rest[0].isspace())
            and (rest.lstrip()[:1] not in tuple(_OPERATORS))
        )
    return ch == "-" and before.isalpha() and after.isalpha()


def _tokens(raw: str) -> list[_Token]:
    text = _ungrouped(unicodedata.normalize("NFC", raw).translate(_PLAIN))
    out: list[_Token] = []
    run = False  # the last character ended nothing: a letter or a digit may go on
    for i, ch in enumerate(text):
        before, after = text[i - 1 : i].strip() if i else "", text[i + 1 : i + 2].strip()
        inside = ch == "'" and before.isalpha() and after.isalpha()
        if ch.isspace() or (not inside and _silent(text, i)):
            run = False
            continue
        plain = unicodedata.normalize("NFKC", ch)
        kind = "a" if inside else _kind(plain[0])
        if run and kind in "ad" and out[-1].kind == kind:
            out[-1].text += plain
            out[-1].after = after
        else:
            out.append(_Token(plain, kind, before, after))
        run = True
    return out


def _kind(ch: str) -> str:
    if ch in "0123456789":
        return "d"
    if unicodedata.category(ch)[0] in "LMN":
        # Each character of a script written without spaces is a word of its own.
        return "c" if "\u3040" <= ch <= "\u30ff" or "\u3400" <= ch <= "\u9fff" else "a"
    return "s"


def _ungrouped(text: str) -> str:
    """``1,606`` as ``1606``. Any other comma between digits stays, and is a sign."""
    out, *parts = text.split(",")
    grouped = False
    for part in parts:
        head = out[len(out.rstrip("0123456789")) :]
        fits = part[:3].isdigit() and len(part) >= 3 and not part[3:4].isdigit()
        grouped = fits and (grouped or (0 < len(head) <= 3 and head[0] != "0"))
        out += part if grouped else "," + part
        grouped = grouped and len(part) == 3
    return out


def _is_code(token: _Token) -> bool:
    """An acronym, a name like readConsent, or a part of a path or a file name: it may be
    said in pieces, "read consent" or "t s"."""
    cased = not token.text.islower() and not token.text.istitle()
    return cased or any(ch and ch in "./_" for ch in (token.before, token.after))


def _pieces(heard: _Form, at: set[int], word: str) -> set[int]:
    out: set[int] = set()
    for start in at:
        end = start + 1
        while end < len(heard) and len("".join(heard[start:end])) < len(word):
            end += 1
        if "".join(heard[start:end]) == word:
            out.add(end)
    return out


def _forms(tokens: list[_Token], i: int) -> tuple[set[_Form], int]:
    """How the token at *i* may be said, and how many tokens that takes in."""
    token = tokens[i]
    before, after = tokens[i - 1] if i else None, tokens[i + 1] if i + 1 < len(tokens) else None
    if token.text == "$" and token.after.isdigit():
        return _dollars(tokens, i)
    if token.kind == "d":
        if (time := _time(tokens, i)) is not None:
            return time, 3
        beside = {t.kind for t in (before, after) if t is not None}
        # "20 5" said as "twenty five" could be 25.
        return ({(token.text,)} if "d" in beside else _readings(token.text)), 1
    forms: set[_Form] = {(token.text.casefold(),)}
    if token.kind == "s":
        forms |= {tuple(words.split()) for words in _SIGN_WORDS.get(token.text, ())}
        if token.text == "-" and after is not None and after.kind == "d" and not token.before:
            forms.add(("minus",))
    return forms, 1


def _time(tokens: list[_Token], i: int) -> set[_Form] | None:
    """``2:45`` as written or as "two forty five", ``6:05`` as "six zero five"."""
    if i + 2 >= len(tokens) or tokens[i + 1].text != ":" or not tokens[i + 1].before.isdigit():
        return None
    hour, minute = tokens[i].text, tokens[i + 2].text
    if len(hour) > 2 or len(minute) != 2 or not tokens[i + 1].after.isdigit():
        return None
    if ":" in (tokens[i].before, tokens[i + 2].after):
        return None
    said = {h + m for h in _readings(hour) for m in _readings(minute) if minute != "00"}
    return {(hour, ":", minute)} | {
        form for form in said if not form[0].isdigit() and not form[-1].isdigit()
    }


def _readings(digits: str) -> set[_Form]:
    """A run of digits as written, as a number, or in pairs (a year)."""
    if digits[0] == "0" and len(digits) > 1:
        return {(digits,), tuple(_ONES[int(d)] for d in digits)}
    forms = {(digits,)} | _number(int(digits))
    if len(digits) in (3, 4) and digits[-2] != "0":
        forms |= {h + t for h in _number(int(digits[:-2])) for t in _number(int(digits[-2:]))}
    return forms


def _number(n: int) -> set[_Form]:
    """``1606`` as "one thousand six hundred six", with and without an "and"."""
    if n < 20:
        return {(_ONES[n],)}
    if n < 100:
        return {(_TENS[n // 10],) + ((_ONES[n % 10],) if n % 10 else ())}
    unit, word = (1000, "thousand") if n >= 1000 else (100, "hundred")
    if n >= 1000**2:
        return set()
    head, rest = {h + (word,) for h in _number(n // unit)}, n % unit
    if not rest:
        return head
    ands: tuple[_Form, ...] = ((), ("and",)) if rest < 100 else ((),)
    return {h + a + t for h in head for a in ands for t in _number(rest)}


def _dollars(tokens: list[_Token], i: int) -> tuple[set[_Form], int]:
    """The amount after a dollar sign: as written, or "... dollars and ... cents"."""
    whole = tokens[i + 1].text
    said = {n + ("dollar" if whole == "1" else "dollars",) for n in _number(int(whole))}
    if i + 3 < len(tokens) and tokens[i + 2].text == "." and tokens[i + 3].kind == "d":
        cents = tokens[i + 3].text
        coins = _number(int(cents)) if len(cents) == 2 and cents != "00" else set()
        name = "cent" if cents == "01" else "cents"
        said = {d + ("and",) + c + (name,) for d in said for c in coins}
        return said | {("$", whole, ".", cents)}, 4
    return said | {("$", whole)}, 2
