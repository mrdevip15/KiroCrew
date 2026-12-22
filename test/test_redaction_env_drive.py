"""A PowerShell ``$env:`` credential whose closing quote is not read is masked to the end of
its line or of the string it sits in, whichever comes first, and never further.

However long the value is, none of it shows past the tag; whatever opens it and however its
``=`` is spaced, the JSON record it sits in keeps every other field and still parses. A stream
writes what the whole text does at every split, until it has held a value 4 KiB.
"""

from __future__ import annotations

import itertools
import json

import pytest

from kiro_crew import security
from kiro_crew.security.redaction_structured import StreamRedactor, redact
from kiro_crew.security.redaction_structured.model import TEXT_AFTER_TAG
from kiro_crew.testing.synthetic_credentials import ALNUM, synth

QUOTES = {"single": "'", "double": '"'}
#: How the ``=`` is spaced; JSON writes the tab as ``\t``.
FORMS = {"glued": ("", ""), "spaced": (" ", " "), "tab": ("\t", "\t"), "blanks": (" " * 12,) * 2}
#: The string fields of :data:`RECORD`, as paths into it.
FIELDS = (("title",), ("cmd",), ("note",), ("meta", "k"), ("tail",))
RECORD = {
    "id": 7,
    "title": "deploy",
    "cmd": "cd C:/w; ./build.ps1",
    "note": "日本語：ＯＫ",
    "meta": {"k": "v", "n": 1.5},
    "tail": "end",
}


def _windows(value: str) -> list[str]:
    return [value[i : i + 8] for i in range(len(value) - 7)]


def _fed(text: str, size: int) -> tuple[str, list]:
    s = StreamRedactor()
    out = "".join(s.feed(text[i : i + size]) for i in range(0, len(text), size))
    return out + s.flush(), s.spans


def _split(text: str, cut: int) -> tuple[str, list]:
    s = StreamRedactor()
    out = s.feed(text[:cut]) + s.feed(text[cut:])
    return out + s.flush(), s.spans


def _with(record: dict, path: tuple[str, ...], text: str) -> dict:
    out = json.loads(json.dumps(record))
    *parents, last = path
    holder = out
    for key in parents:
        holder = holder[key]
    holder[last] = text
    return out


@pytest.mark.parametrize("quote", QUOTES)
@pytest.mark.parametrize("form", ["glued", "spaced"])
def test_a_value_past_the_literal_limit_is_masked_whole(quote: str, form: str) -> None:
    """A value of 520 characters with no closing quote: the mask runs past the 512 a quote is
    looked for in, to the end of its line or JSON string, so not even its last 8 show."""
    value = synth(520, ALNUM, 50270)
    left, right = FORMS[form]
    head = f"Write-Host go; $env:API_KEY{left}={right}{QUOTES[quote]}"
    record = {"command": head + value, "next": "Write-Host done"}
    for text, want in (
        (f"{head}{value}\nWrite-Host done", f"{head}{TEXT_AFTER_TAG}\nWrite-Host done"),
        (json.dumps(record), json.dumps({**record, "command": head + TEXT_AFTER_TAG})),
    ):
        whole = redact(text)
        assert whole[0] == want
        assert not any(w in whole[0] for w in _windows(value))
        assert security.redact_credentials(text)[0] == want
        for size in (1, 7, 64, 512):
            assert _fed(text, size) == whole, size


def test_a_stream_masks_a_value_whose_end_has_not_come_within_its_hold() -> None:
    """A stream holds a value whose end it has not read 4 KiB from its start, then masks it with
    the rest of its line, even where the whole text ends it at its JSON string: the next line is
    sent, and no part of the value is."""
    value = synth(6000, ALNUM, 50271)
    head = "$env:API_KEY = '"
    text = f"{head}{value}\nWrite-Host done"
    assert _fed(text, 256)[0] == redact(text)[0] == f"{head}{TEXT_AFTER_TAG}\nWrite-Host done"
    text = json.dumps({"c": head + value, "d": "x"}) + "\nnext"
    assert json.loads(redact(text)[0].split("\n")[0]) == {"c": head + TEXT_AFTER_TAG, "d": "x"}
    assert _fed(text, 256)[0] == '{"c": "' + head + TEXT_AFTER_TAG + "\nnext"


_CASES = list(itertools.product(QUOTES, FORMS, (511, 512, 513, 1100)))


@pytest.mark.parametrize(
    "quote, form, n, turn",
    [(*case, turn) for turn, case in enumerate(_CASES)],
    ids=["-".join(map(str, case)) for case in _CASES],
)
def test_a_cut_off_value_in_one_field_keeps_every_other_field(
    quote: str, form: str, n: int, turn: int
) -> None:
    """Any one string field of a record replaced by a cut-off assignment: the redacted record
    parses, every other field is unchanged, that field keeps its text up to the opening quote,
    and no 8 characters of the value show; ASCII-escaped or not, whole and at every split of a
    stream (one field and escaping per case, turning through them all)."""
    value = synth(n, ALNUM, 50272 + n)
    left, right = FORMS[form]
    head = f"run: $env:API_KEY{left}={right}{QUOTES[quote]}"
    windows = _windows(value)
    for i, (path, ascii_only) in enumerate(itertools.product(FIELDS, (True, False))):
        text = json.dumps(_with(RECORD, path, head + value), ensure_ascii=ascii_only)
        whole = redact(text)
        assert json.loads(whole[0]) == _with(RECORD, path, head + TEXT_AFTER_TAG)
        assert not any(w in whole[0] for w in windows)
        assert json.loads(security.redact_credentials(text)[0]) == json.loads(whole[0])
        if i == turn % (len(FIELDS) * 2):
            for cut in range(1, len(text)):
                assert _split(text, cut) == whole, cut


@pytest.mark.parametrize("eq", ["=", " = "])
def test_a_quote_ends_the_mask_only_inside_a_string(eq: str) -> None:
    """A ``"`` as written ends the mask of a cut-off value only inside a ``"`` string as JSON
    writes one, opened after ``:``, ``,``, ``[`` or ``{`` or first on its line. After a quote in a
    sentence, an inch mark or ``echo "`` it is a character of the value, so a value holding one
    before ``,`` ``}`` ``]`` or ``:`` is masked to the end of its line, never less than main
    masks it. Inside one it ends that string, so a record keeps every member, even the one main's
    reading of a cut-off value runs into, however long or indented the record is; whole and
    streamed."""
    head = f"$env:API_KEY{eq}'"
    for value in (
        'xK9#pQ"]Lm2vQ8wR4z',
        '{"user":"svc","pass":"Zq8vN2kLmP4xR7tY"}',
        'Ab3dE9":Zr4tW8xQ2',
    ):
        for lead in ("", "Write-Host 'He said \"hi'; ", '5" screen; ', 'echo "; ', '# a "b\n'):
            text = f"{lead}{head}{value}'; ./run.ps1"
            whole = redact(text)
            assert whole[0] == lead + head + TEXT_AFTER_TAG
            for size in (1, 64):
                assert _fed(text, size) == whole
    value = synth(16, ALNUM, 50274)
    for lead, indent in itertools.product(("", "x" * 1100), (None, 2)):
        record = {"detail": lead, "c": head + value, "d": "it's", "session": "origin"}
        text = json.dumps(record, indent=indent)
        whole = redact(text)
        assert json.loads(whole[0]) == {**record, "c": head + TEXT_AFTER_TAG}
        for size in (7, 1024):
            assert _fed(text, size) == whole
