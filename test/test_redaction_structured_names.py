"""Labelled values after a listed credential name, the command-line and ``.netrc``
readers, and private keys masked body only (synthetic values only)."""

from __future__ import annotations

import base64
import json
import shlex
from collections.abc import Iterator
from typing import Any

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from named_cases_helpers import named_cases
from redaction_structured_cases import (
    COMMAND_PAST_A_QUOTE,
    HEX,
    PEM_BEGIN,
    PEM_BODY,
    PEM_END,
    assert_linear_work,
    escaped_quote_values,
    escaped_quotes,
)

from kiro_crew import security
from kiro_crew.security.redaction_structured import (
    TAG,
    StreamRedactor,
    TableError,
    build_table,
    redact,
)
from kiro_crew.security.redaction_structured.model import TEXT_AFTER_TAG
from kiro_crew.security.redaction_structured.table import ROWS, TABLE
from kiro_crew.testing.synthetic_credentials import (
    ALNUM,
    aws_secret,
    github_classic,
    synth,
)

LABELLED = next(r for r in TABLE.known_keys if r.id == "labelled.secret")


def _secret_rules(text: str) -> list[str]:
    return [rule for _, _, rule, tier in redact(text)[1] if tier == "secret"]


# ── The listed names ──

#: Common credential names the ``labelled.secret`` row lists, each read in four spellings.
_LISTED = """PASSWORD DB_PASSWORD DATABASE_PASSWORD POSTGRES_PASSWORD MYSQL_PASSWORD REDIS_PASSWORD
ADMIN_PASSWORD SMTP_PASSWORD MYSQL_PWD PASSWD SECRET SECRET_KEY CLIENT_SECRET APP_SECRET
JWT_SECRET API_SECRET API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY ACCESS_TOKEN REFRESH_TOKEN
AUTH_TOKEN GITHUB_TOKEN GH_TOKEN NPM_TOKEN SLACK_BOT_TOKEN SENTRY_AUTH_TOKEN TWILIO_AUTH_TOKEN
PGPASSWORD AUTHORIZATION_TOKEN TOKEN""".split()
#: Known gaps: credential names the row does not list. An opaque value after one stays
#: visible; a value of a published format is still masked by its format row.
_UNLISTED = """EMAIL_PASSWORD LDAP_PASSWORD RABBITMQ_PASSWORD KEYSTORE_PASSWORD DB_PASS SMTP_PASS
SESSION_SECRET COOKIE_SECRET WEBHOOK_SECRET SIGNING_SECRET SENDGRID_API_KEY STRIPE_SECRET_KEY
ACCESS_KEY STORAGE_ACCESS_KEY PRIVATE_KEY API_TOKEN BEARER_TOKEN GITLAB_TOKEN DB_CREDENTIALS
BASIC_AUTH""".split()


def test_the_row_lists_the_names_these_tests_read() -> None:
    keys = {k.replace(".", "").replace("_", "").lower() for k in LABELLED.keys}
    assert {n.replace("_", "").lower() for n in _LISTED} <= keys
    assert not {n.replace("_", "").lower() for n in _UNLISTED} & keys


def _spellings(name: str) -> list[str]:
    words = name.lower().split("_")
    camel = words[0] + "".join(w.title() for w in words[1:])
    return [name, name.lower(), camel, "-".join(words)]


@pytest.mark.parametrize("name", _LISTED)
def test_an_opaque_value_after_a_listed_name_is_masked_in_every_spelling(name: str) -> None:
    value = synth(32, ALNUM, 70)
    for spelling in _spellings(name):
        for text in (
            f"{spelling}={value}\n",
            f"  {spelling}: {value}\n",
            f'{{"{spelling}": "{value}"}}',
        ):
            assert redact(text)[0] == text.replace(value, TAG), text
    flag = "--" + "-".join(name.lower().split("_"))
    assert redact(f"tool {flag} {value} x")[0] == f"tool {flag} {TAG} x"


@pytest.mark.parametrize("name", _UNLISTED)
def test_stays_visible_known_gap_an_opaque_value_after_an_unlisted_name(name: str) -> None:
    value = synth(32, ALNUM, 70)
    for spelling in _spellings(name):
        for text in (
            f"{spelling}={value}\n",
            f"  {spelling}: {value}\n",
            f'{{"{spelling}": "{value}"}}',
        ):
            assert redact(text)[0] == text, text
    flag = "--" + "-".join(name.lower().split("_"))
    assert redact(f"tool {flag} {value} x")[0] == f"tool {flag} {value} x"


@pytest.mark.parametrize(
    "key",
    ["author", "AUTHOR_NAME", "NextToken", "nextPageToken", "csrf_token", "PASSWORD_FILE"],
)
def test_a_name_that_is_no_credential_name_stays(key: str) -> None:
    text = f"{key}={synth(32, ALNUM, 69)}\n"
    assert redact(text)[0] == text


def test_stays_visible_known_gap_a_name_that_only_holds_the_aws_words() -> None:
    """``MyAppSecretAccessKey`` is neither the AWS label nor a listed name."""
    text = f"MyAppSecretAccessKey={aws_secret()}"
    assert redact(text)[0] == text


def test_the_aws_names_keep_their_own_value_gate() -> None:
    # Owner decision O1b: the AWS label rows read the AWS value shapes only, so another
    # value after an exact AWS name stays.
    value = synth(32, ALNUM, 71)
    for text in (f"AWS_SECRET_ACCESS_KEY={value}", f'{{"SessionToken": "{value}"}}'):
        assert redact(text)[0] == text


def test_a_listed_credential_name_beats_the_git_row() -> None:
    # Owner ruling R4: a label is the evidence; the object-name row is only an alphabet
    # and a length. A webhook or JWT secret is often 40 or 64 hex characters.
    sha = synth(40, HEX, 72)
    assert redact(f"JWT_SECRET={sha}\n")[0] == f"JWT_SECRET={TAG}\n"


def test_a_yaml_value_and_a_code_name() -> None:
    assert redact("  password: hunter2hunter2\n")[0] == f"  password: {TAG}\n"
    assert redact("db_password = abc123XYZ789\n")[0] == f"db_password = {TAG}\n"
    for text in (
        "    password: SecretStr\n",
        "    token: Optional[str] = None\n",
        "password = user_password\n",
    ):
        assert redact(text)[0] == text


@pytest.mark.parametrize(
    "lead", ["q ", "line\nq ", "'", '"', "[", "{", "x,", "q export ", "WARNING:root:"]
)
def test_an_assignment_after_a_word_or_an_opener_is_masked(lead: str) -> None:
    # The same pair the line-start reader masks, later on a line.
    value = "FAKEfake0000TESTtest1111"
    assert redact(f"{lead}password={value}")[0] == f"{lead}password={TAG}"
    if lead.endswith(" "):
        assert redact(f"{lead}secret = {value}")[0] == f"{lead}secret = {TAG}"
    # A bare name with no digit still reads as a code variable there.
    for text in (f"{lead}password=user_password", f"{lead}password=pw"):
        assert redact(text)[0] == text


@pytest.mark.parametrize(
    ("lead", "close"), [("{", "}"), ("[", "]"), ("{u=b, ", "}"), ("request failed (", ") at 3")]
)
def test_an_assignment_inside_closed_brackets_is_masked(lead: str, close: str) -> None:
    value = "FAKEfake0000TESTtest1111"
    assert redact(f"{lead}password={value}{close}")[0] == f"{lead}password={TAG}{close}"
    # A call or an index there is still code.
    for text in (f"{lead}password=getpass(){close}", f"{lead}password=x[0]{close}"):
        assert redact(text)[0] == text


def test_after_a_colon_only_an_unquoted_value_is_read_up_to_a_colon() -> None:
    value = "FAKEfake0000TESTtest1111"
    assert redact(f"WARNING:root:password={value}:x")[0] == f"WARNING:root:password={TAG}:x"
    # A ``sed`` body with ``:`` as its delimiter, a quoted binding, a Ruby hash key, a regex
    # group and a search for the log lines stay.
    for text in (
        "sed -i 's:password=.*:password=REDACTED:' app.conf",
        'sed -E \'s:api_key="[A-Za-z0-9]+":api_key="REDACTED":\' cfg',
        '<GoogleMap :api-key="apiKey" />',
        "User.new(:login=>login, :password=>password)",
        r"re.compile(r'(?:password=|token=)(\S+)')",
        "(?i:password=.*?|pwd=.*?)",
        "grep -E 'WARNING:root:password=|WARNING:root:api_key=' app.log",
    ):
        assert redact(text)[0] == text


@pytest.mark.parametrize("drive", ["$env:", "$Env:", "$ENV:"])
def test_a_quoted_value_set_on_the_environment_drive_is_masked(drive: str) -> None:
    value = "FAKEfake0000TESTtest1111"
    # Read as after ``export``: only the value is masked, a blank-led one too.
    for quote in ("'", '"'):
        for written in (value, f" {value}"):
            text = f"{drive}API_KEY={quote}{written}{quote}; ./deploy.ps1"
            assert redact(text)[0] == f"{drive}API_KEY={quote}{TAG}{quote}; ./deploy.ps1"
    args = json.dumps({"command": f'{drive}API_KEY="{value}"'})
    assert redact(args)[0] == json.dumps({"command": f'{drive}API_KEY="{TAG}"'})
    # A ``$`` that is not a whole reference is part of a written value.
    for written in (
        "'$3cr!tPa55w0rdFAKE'",
        '"$-Zq9vLm2Rt7XwFAKE"',
        '"$!Zq9vLm2Rt7XwFAKE"',
        '"$PREFIX-Zq9vLm2Rt7XwFAKE"',
    ):
        quote = written[0]
        text = f"{drive}DB_PASSWORD={written}"
        assert redact(text)[0] == f"{drive}DB_PASSWORD={quote}{TAG}{quote}"
    # An assignment inside a command string is read, a ``\"``-quoted one too.
    nested = f"pwsh -Command \"{drive}API_KEY='{value}'; ./run.ps1\""
    assert redact(nested)[0] == f"pwsh -Command \"{drive}API_KEY='{TAG}'; ./run.ps1\""
    for written in (value, f" {value}"):
        text = f'pwsh -Command "{drive}API_KEY=\\"{written}\\"; ./run.ps1"'
        assert redact(text)[0] == f'pwsh -Command "{drive}API_KEY=\\"{TAG}\\"; ./run.ps1"'
    # A whole reference is not a written value.
    for text in (
        f'{drive}API_KEY="$secret"',
        f'{drive}API_KEY="${{token}}"',
        f'{drive}API_KEY="$(Get-Secret)"',
        f'{drive}API_KEY="$_"',
        f'{drive}GH_TOKEN="$env:GITHUB_TOKEN"',
        f'{drive}API_KEY="$global:apiKey"',
        json.dumps({"command": f'{drive}GH_TOKEN="$env:GITHUB_TOKEN"'}),
    ):
        assert redact(text)[0] == text
    # An empty string clears the variable.
    for text in (
        f"{drive}API_KEY=''; {drive}TOKEN=''",
        f"{drive}API_KEY=''; Write-Output 'ready to go now'",
        f"& {{{drive}GITHUB_TOKEN=''}}; gh auth status; Write-Host ''",
        json.dumps({"command": f"{drive}GITHUB_TOKEN=''\n{drive}NPM_TOKEN=''"}),
    ):
        assert redact(text)[0] == text
    # The drive's string closing right after the ``=`` or the value's opening quote: no value.
    closing = f'lines.append("{drive}GITHUB_TOKEN=" + token + ";")'
    opening = f'lines.append("{drive}GITHUB_TOKEN=\'" + token + "\'")'
    for text in (
        f'Write-Host "{drive}PASSWORD=" + $pw + " done"',
        f"Write-Output '{drive}API_KEY='; Write-Output 'ready'",
        closing,
        json.dumps({"command": closing}),
        f'cmd = "{drive}API_KEY=\'" + api_key + "\'"',
        f"cmd = '{drive}API_KEY=\"' + key + '\"'",
        opening,
        json.dumps({"command": opening}),
    ):
        assert redact(text)[0] == text


@pytest.mark.parametrize("drive", ["$env:", "$Env:", "$ENV:"])
def test_a_plain_quoted_value_on_the_environment_drive_is_masked_with_blanks(drive: str) -> None:
    # No quote, backtick or backslash inside: only the value is masked, with blanks or tabs
    # on one side of the ``=``, both or neither; plain, as a JSON string (where a tab is
    # ``\t``), mid-string before a field holding an apostrophe, and in ``pwsh -Command``.
    blanks = (("", ""), (" ", ""), ("", " "), (" ", " "), ("  ", "  "), ("\t", "\t"), ("\t", ""))
    for quoted in (
        "'FAKEfake0000TESTtest1111'",
        "'$3cr!tPa55w0rdFAKE'",
        '"FAKEfake0000TESTtest1111"',
    ):
        for left, right in blanks:
            line = f"{drive}API_KEY{left}={right}{quoted}; ./deploy.ps1"
            masked = line.replace(quoted[1:-1], TAG)
            assert redact(line)[0] == masked
            assert redact(json.dumps({"command": line}))[0] == json.dumps({"command": masked})
            after = {"error": "It's done"}
            text = json.dumps({"command": f"cd x; {line}", **after})
            assert redact(text)[0] == json.dumps({"command": f"cd x; {masked}", **after})
            if quoted[0] == "'":
                nested = f'pwsh -Command "cd x; {line}"'
                assert redact(nested)[0] == nested.replace(quoted[1:-1], TAG)
    # What stays as written after a glued ``=`` stays with blanks on either side too.
    for eq in (" =", "= ", " = ", "\t=\t"):
        for line in (
            f'{drive}API_KEY{eq}"$secret"',
            f'{drive}GH_TOKEN{eq}"$env:GITHUB_TOKEN"',
            f"{drive}API_KEY{eq}''; Write-Output 'ready to go now'",
            f'{drive}API_KEY{eq}"your-api-key"',
            f"{drive}API_KEY{eq}'<your-api-key>'",
            f"{drive}API_KEY{eq}Read-Host 'key'",
            f'Write-Host "{drive}PASSWORD{eq}" + $pw + " done"',
            f'cmd = "{drive}API_KEY{eq}\'" + api_key + "\'"',
        ):
            for text in (line, json.dumps({"command": line})):
                assert redact(text)[0] == text


def _redact_streamed(text: str, sizes: tuple[int, ...] = (1, 7, 64)) -> tuple[str, list]:
    """``redact(text)``, after checking that a stream fed *text* in pieces of each size
    writes the same text and spans."""
    whole = redact(text)
    for size in sizes:
        s = StreamRedactor()
        out = "".join(s.feed(text[i : i + size]) for i in range(0, len(text), size))
        assert (out + s.flush(), s.spans) == whole, (text, size)
    return whole


@pytest.mark.parametrize("drive", ["$env:", "$Env:", "$ENV:"])
def test_a_drive_value_is_masked_to_where_powershell_closes_it(drive: str) -> None:
    # PowerShell's own escapes inside the value (its quote doubled, as written or curly, a
    # backtick in double quotes) and what closes nothing there (the other quote, a backslash,
    # a quote of the other family): only the value is masked and every statement after it
    # stays, plain and in a JSON record, whole and streamed.
    run = "; Remove-Item -Recurse -Force ./build"
    for q, inners in (
        ("'", ("''", "\u2019\u2019", "`", "\\", "\u201d")),
        ('"', ('""', "\u201d\u201d", '`"', "``", "'", "\\", "\u2019")),
    ):
        for inner in inners:
            for value in (f"ab{inner}cdEFGH12", f"$env:FOO{inner}cdEFGH12"):
                for eq in ("=", " = ", "\t="):
                    for before in ("", 'Write-Host "ok"; '):
                        head = f"{before}{drive}API_KEY{eq}{q}"
                        line, masked = f"{head}{value}{q}{run}", f"{head}{TAG}{q}{run}"
                        assert _redact_streamed(line, (7,))[0] == masked
                        record = {"command": line, "error": "It's done"}
                        text = json.dumps(record)
                        assert json.loads(_redact_streamed(text, (7,))[0]) == {
                            **record,
                            "command": masked,
                        }
    # A ``"`` inside a single-quoted value: as written it may end the JSON string the drive
    # sits in, so the value is masked to the end of its line; JSON-escaped it is a character of
    # the value. A value whose JSON string ends before its closing quote (a command split across
    # ``pwsh`` arguments, an unclosed value before the next member) is masked to the end of that
    # string, never closed at a quote in another member, and every other item and member stays.
    head = f"{drive}API_KEY = '"
    assert _redact_streamed(f"{head}ab\"cdEFGH12'{run}")[0] == head + TEXT_AFTER_TAG
    record = {"command": f"{head}ab\"cdEFGH12'{run}", "error": "It's done"}
    assert json.loads(_redact_streamed(json.dumps(record))[0]) == {
        **record,
        "command": f"{head}{TAG}'{run}",
    }
    for items, at in (
        (["pwsh", "-c", f"{head}sEcr3tab", f"cdEFGH12'{run}", "-NoProfile"], 2),
        (
            {
                "error": f"run failed: {head}sk-live-abc123def456",
                "hint": "Don't paste keys; it's unsafe",
            },
            "error",
        ),
        ({"command": f"{head}sEcr3tvalue", "a": f"b'{run}"}, "command"),
    ):
        out = json.loads(_redact_streamed(json.dumps(items))[0])
        items[at] = items[at][: items[at].index(head) + len(head)] + TEXT_AFTER_TAG
        assert out == items
    # The JSON layouts a trace or a tool call writes keep every item and member.
    cmd = f"{drive}API_KEY = 'ab''cdEFGH12'{run}"
    for text in (
        f'[\n  0, "{cmd}", "next"\n]',
        f'[\n  true, "{cmd}",\n  "next"\n]',
        json.dumps({"output": "y" * 1100, "command": cmd, "error": "It's done"}, indent=2),
        json.dumps(["pwsh", "-c", cmd, "It's " + "x" * 600]),
        json.dumps({cmd: 1, "b": 2}),
    ):
        whole = _redact_streamed(text, (1, 64))
        assert json.loads(whole[0]) == json.loads(text.replace("ab''cdEFGH12", TAG))
    # Where the readings of the value disagree on its closing quote (a curly quote of its own
    # family, a quote pair of mixed spelling, a backslash before a double quote), or it does
    # not close on its line, or it holds a lookup that is not flat: masked to the end of its
    # line by the tag that says so; a line break ends it.
    for q, values in (
        ("'", ("ab\u2019cdEFGH12'", "ab'\u2019cdEFGH12'", "abcdEFGH12", "ab''cdEFGH12")),
        ('"', ('ab\u201dcdEFGH12"', 'ab\\"cdEFGH12"', "$(Get-Secret -Name 'x')\"", '$($k)\\x"')),
    ):
        for value in values:
            head = f"{drive}API_KEY = {q}"
            text = f"{head}{value}{run}\nWrite-Host done"
            assert _redact_streamed(text)[0] == f"{head}{TEXT_AFTER_TAG}\nWrite-Host done"
            # In a JSON record, where a backslash before a quote is written ``\\\"``, the value
            # is masked to the end of its JSON string, so the record parses.
            text = json.dumps({"command": f"{head}{value}{run}"})
            cut = text.index("API_KEY = ") + len("API_KEY = ") + (1 if q == "'" else 2)
            assert _redact_streamed(text, (7,))[0] == text[:cut] + TEXT_AFTER_TAG + '"}'
    # A plain value of 512 characters is a literal; one of 513, and a value that does not close
    # within 512, is masked to the end of its line, none of it shown.
    for q in ("'", '"'):
        for eq in ("=", " = "):
            for n in (512, 513):
                head, value = f"{drive}API_KEY{eq}{q}", synth(n)
                masked = f"{TAG}{q}; x" if n == 512 else TEXT_AFTER_TAG
                assert redact(f"{head}{value}{q}; x")[0] == head + masked
            head, value = f"{drive}API_KEY{eq}{q}", synth(254) + q * 2 + synth(256)
            assert redact(f"{head}{value}{q}; x")[0] == f"{head}{TAG}{q}; x"
            value += "x"
            assert redact(f"{head}{value}{q}; x")[0] == head + TEXT_AFTER_TAG
    # A value PowerShell closes is masked at any length; one that does not close, with fewer than
    # 6 characters before the end of its line or of the JSON string it sits in, is read as any
    # quoted value, here not at all.
    assert redact(f"{drive}API_KEY = 'a''b'; x")[0] == f"{drive}API_KEY = '{TAG}'; x"
    for text in (
        f"{drive}API_KEY = '\nWrite-Host done",
        f"{drive}API_KEY='ab\"c",
        f'"{drive}API_KEY=\'a"',
        f'["{drive}PASSWORD = \'p4ss"]',
    ):
        assert _redact_streamed(text)[0] == text
    # A full-width quote is no quote to PowerShell, so it doubles no quote: the value closes at
    # the curly quote after it, the readings disagree, and the rest of the line is masked.
    tail = "; Remove-Item -Recurse -Force ./build; echo "
    for q, fw, curly in (("'", "\uff07", "\u2019"), ('"', "\uff02", "\u201d")):
        head = f"{drive}API_KEY = {q}"
        line = f"{head}ab3dEF{fw}{curly}{tail}{q}done{q}"
        assert _redact_streamed(line)[0] == head + TEXT_AFTER_TAG
        record, opened = json.dumps({"command": line}), json.dumps(head)[1:-1]
        cut = record.index(opened) + len(opened)
        assert redact(record)[0] == record[:cut] + TEXT_AFTER_TAG + '"}'
    # A line of such assignments, also in one JSON string: each value is masked on its own, so
    # a stream sends the line as it comes.
    for glue, d in ((" = ", drive), ("=", drive), (" = ", "\uff04" + drive[1:])):
        line = f"{d}API_KEY{glue}'ab''cdEFGH12'; " * 200
        for text in (line, json.dumps({"c": line}, ensure_ascii=False)):
            whole = redact(text)
            assert whole[0] == text.replace("ab''cdEFGH12", TAG)
            s = StreamRedactor()
            outs = [s.feed(text[i : i + 200]) for i in range(0, len(text), 200)]
            assert ("".join(outs) + s.flush(), s.spans) == whole
            assert all(outs[1:])


@pytest.mark.parametrize("drive", ["$env:", "$Env:"])
def test_a_mask_to_the_end_of_the_line_stops_at_the_next_assignment(drive: str) -> None:
    # A value its readings close at different quotes is masked up to the next ``$env:``
    # assignment of a quoted value, whatever its name and however many blanks sit around its
    # ``=``, which is read on its own, so the commands after a value that closes stay, whole
    # and streamed. One holding a ``$(`` they do not read may hold that assignment, and is
    # masked to the end of its line.
    for eq in ("=", " = ", " " * 9 + "=" + " " * 9):
        for name in ("API_KEY", "PATH"):
            nxt = f"{drive}{name}{eq}'xyzxyzxyz1'; run"
            kept = nxt.replace("xyzxyzxyz1", TAG) if name == "API_KEY" else nxt
            head = f"{drive}PASSWORD = '"
            text = f"{head}ab\u2019cdefgh'; {nxt}"
            assert _redact_streamed(text)[0] == head + TEXT_AFTER_TAG + kept
            head = f'{drive}PASSWORD = "'
            text = f"{head}$(Get-Secret -Name 'a' -AsPlainText)\"; {nxt}"
            assert _redact_streamed(text)[0] == head + TEXT_AFTER_TAG
    # An assignment is a stop however many blanks sit around its ``=``, and its value is masked
    # on its own.
    far = f"{drive}PASSWORD = 'ab\u2019cd' {drive}API_KEY{' ' * 520}= 'xyzxyzxyz1'"
    cs, stop = far.index("ab"), far.index(f"{drive}API_KEY")
    rest = far[stop:].replace("xyzxyzxyz1", TAG)
    assert _redact_streamed(far, (64,))[0] == far[:cs] + TEXT_AFTER_TAG + rest
    # A line of values no reading closes: each is masked on its own, so a stream, which holds
    # a value as far as its mask can reach (the next assignment), sends the line as it comes.
    for unit in ("'ab\u2019cdEFGH12'; ", "\"$(Get-Secret -Name 'a')\"; "):
        line = f"{drive}API_KEY = {unit}" * 200
        for text in (line, json.dumps({"c": line}, ensure_ascii=False)):
            whole = redact(text)
            assert whole[0].count(TEXT_AFTER_TAG) == 200
            s = StreamRedactor()
            outs = [s.feed(text[i : i + 1024]) for i in range(0, len(text), 1024)]
            assert ("".join(outs) + s.flush(), s.spans) == whole
            assert all(outs[1:])


@pytest.mark.parametrize("drive", ["$env:", "$Env:"])
def test_a_mask_reaches_past_the_next_assignment_where_a_reading_of_the_value_does(
    drive: str,
) -> None:
    # Where a reading of the value runs past the next ``$env:`` assignment, that assignment
    # is text of the value, and the mask reaches as far as the reading does: to the quote
    # PowerShell closes it at (``'’`` and ``’'`` are quotes written doubled), or,
    # when it does not close on its line, to the end of the line or of the JSON string.
    doubled = f"{drive}PASSWORD=''\u2019p4ssw0rd{drive}API_KEY = '\u2019\u2019's3cr3tz\u2019"
    unclosed = f"{drive}PASSWORD = \"p4 {drive}API_KEY = 'abcdefgh'; s3cr3tz"
    assert _redact_streamed(doubled)[0] == f"{drive}PASSWORD='{TEXT_AFTER_TAG}\u2019"
    assert _redact_streamed(unclosed)[0] == f'{drive}PASSWORD = "{TEXT_AFTER_TAG}'
    record = json.dumps(
        {"command": f"{drive}API_KEY = \"\u2019\u2019{drive}API_KEY = '\u201cp4ssw0rd\\'s3cr3tz"},
        ensure_ascii=False,
    )
    out = _redact_streamed(record)[0]
    assert "p4ssw0rd" not in out and "s3cr3tz" not in out
    assert json.loads(out) == {"command": f'{drive}API_KEY = "{TEXT_AFTER_TAG}'}


@pytest.mark.parametrize("drive", ["$env:", "$Env:"])
def test_a_value_a_reading_does_not_read_to_its_end_is_masked_past_the_next_assignment(
    drive: str,
) -> None:
    # A value holding a ``$(`` no reading reads, or running past 512 characters, may hold
    # the next ``$env:`` assignment as its text: the mask runs over it, even where that
    # assignment's own value closes, to the end of the line or of the string it sits in, plain
    # and in a JSON record, whole and streamed.
    for text in (
        f"{drive}TOKEN=\"$($a){drive}TOKEN='a''b'K9xQ\"",
        f"{drive}TOKEN = \"$($a) {drive}TOKEN = 'a''b' K9xQ\"; echo ok",
        f"{drive}API_KEY = \"$(Get-Secret -Name 'x') {drive}PASSWORD = 'ab''cd' K9xQ\"; echo ok",
    ):
        head = text[: text.index('"') + 1]
        assert _redact_streamed(text)[0] == head + TEXT_AFTER_TAG
        for ascii_only in (True, False):
            out = _redact_streamed(json.dumps({"command": text}, ensure_ascii=ascii_only))[0]
            assert "K9xQ" not in out and "echo" not in out
    long = f"{drive}API_KEY = \"{'x' * 100}{drive}PASSWORD='p''w'{'y' * 500}\""
    cs = long.index('"') + 1
    assert _redact_streamed(long, (64,))[0] == long[:cs] + TEXT_AFTER_TAG


@pytest.mark.parametrize("drive", ["$env:", "$Env:"])
def test_a_value_in_a_json_string_is_masked_to_the_end_of_that_string(drive: str) -> None:
    # A value opened by ``\\"`` sits in a JSON string, which a ``"`` as written followed by
    # ``,``, ``}``, ``]`` or a line end ends: a value no reading reads to its end is masked up to
    # it, past an escaped line break, which a PowerShell string runs on past, so the record
    # parses with every other member and item, in a one-line or indented record, a file's text
    # and an array, whole and streamed. A ``"`` a command line holds as written ends no mask
    # unless blanks and ``,``, ``}``, ``]`` or ``:`` follow it, as after a JSON string.
    head = f'{drive}OPENAI_API_KEY = "'
    line, masked = head + "$(Get-Secret -Name 'OpenAI' -AsPlainText)\"", head + TEXT_AFTER_TAG
    secret = synth(20, ALNUM, 50272)
    rest = f'\n{secret}"\npython app.py\nRemove-Item -Recurse -Force C:/w/data\n'
    for doc, out in (
        ({"command": line + "; echo ok", "cwd": "C:/w"}, {"command": masked, "cwd": "C:/w"}),
        (
            {"file_text": line[:-1] + rest, "path": "C:/w/run.ps1"},
            {"file_text": masked, "path": "C:/w/run.ps1"},
        ),
        ({"c": head + "\r\n\"\"$(Get-Secret -Name 'x')" + secret + '"; ok'}, {"c": masked}),
        (["pwsh", "-c", line, "next"], ["pwsh", "-c", masked, "next"]),
    ):
        for indent in (None, 2):
            assert json.loads(_redact_streamed(json.dumps(doc, indent=indent))[0]) == out
    for text in (
        f'C:\\> pwsh -Command "{drive}API_KEY = \\"`b"{secret}\\""',
        f'pwsh -c "{drive}API_KEY = \\"$(Get-Secret \'x\')ab"{secret}\\""',
    ):
        assert _redact_streamed(text)[0] == text[: text.index('\\"') + 2] + TEXT_AFTER_TAG + '"'


@pytest.mark.parametrize("drive", ["$env:", "$Env:"])
def test_a_flat_subexpression_on_the_drive_stays_as_written(drive: str) -> None:
    # One ``$( ... )`` with no quote, backtick, ``$`` or bracket inside, also holding a
    # backslash, names a command: as written, glued or spaced, plain and in JSON, whole and
    # streamed. Inside a longer value it is read through; any other lookup is not read, so
    # the value is masked to the end of its line.
    for eq in ("=", " = ", "\t=\t"):
        for value in ("$(Get-Content .\\key.txt)", "$(Get-Secret -Name OpenAI -AsPlainText)"):
            line = f'{drive}API_KEY{eq}"{value}"; python app.py'
            for text in (line, json.dumps({"command": line, "cwd": "C:/w"})):
                assert _redact_streamed(text, (7,))[0] == text
        head = f'{drive}API_KEY{eq}"'
        line = f'{head}$(Get-Content .\\k)""ab12cdEFGH"; python app.py'
        assert redact(line)[0] == f'{head}{TAG}"; python app.py'
        for value in ("$(Get-Secret -Name 'x')", "$($k)\\x"):
            line = f'{head}{value}"; python app.py'
            assert redact(line)[0] == head + TEXT_AFTER_TAG


def test_a_full_width_opening_quote_on_a_json_line_is_masked_not_failed() -> None:
    # The CJK pass reads a full-width ``＇`` as a quote: the value it opens, which closes
    # nowhere on its line, is masked to the end of its JSON string, and the text is not replaced
    # whole.
    for text in (
        '{"c": "$env:API_KEY = \uff07ab\'\'cdefgh; run", "x": "y"}',
        '["pwsh", "-c", "$env:PASSWORD = \uff07it\'\'s-secret; run", "-NoProfile"]',
    ):
        whole = _redact_streamed(text, (7,))
        kept = text[text.index('; run"') + len("; run") :]
        assert whole[0] == text[: text.index("\uff07") + 1] + TEXT_AFTER_TAG + kept


def test_a_drive_value_is_read_through_any_blanks_and_quote_pairs() -> None:
    # Any run of blanks either side of ``=``, and every pair of quotes after a value's closing
    # quote: its own quote doubled is read as PowerShell reads it, a pair of mixed spelling
    # (straight then curly, as written or JSON-escaped), which PowerShell reads as doubled and
    # a reader of straight quotes does not, to the end of the line. Whole and streamed.
    cases: dict[str, str] = {}
    values = (
        ("'FAKEfake0000TESTtest1111'; run", f"'{TAG}'; run"),
        ("'ab''cdEFGH12'; run", f"'{TAG}'; run"),
    )
    for count in (0, 1, 8, 9, 40):
        for pad in dict.fromkeys((" " * count, "\t" * count)):
            for eq in dict.fromkeys((f"{pad}=", f"={pad}", f"{pad}={pad}")):
                for value, masked in values:
                    line, out = f"$env:API_KEY{eq}{value}", f"$env:API_KEY{eq}{masked}"
                    cases[line] = out
                    cases[json.dumps({"command": line})] = json.dumps({"command": out})
    for q, family in (("'", "'\u2018\u2019\u201a\u201b"), ('"', '"\u201c\u201d\u201e')):
        for pair in family:
            line = f"$env:API_KEY = {q}FAKEfake0000{q}{pair}TESTtest1111{q}; run"
            if pair == q:
                out = f"$env:API_KEY = {q}{TAG}{q}; run"
            else:
                out = f"$env:API_KEY = {q}{TEXT_AFTER_TAG}"
            cases[line] = out
            for ascii_only in (True, False):
                text = json.dumps({"c": line}, ensure_ascii=ascii_only)
                cases[text] = (
                    json.dumps({"c": out}, ensure_ascii=ascii_only)
                    if pair == q
                    else text[: text.index("FAKE")] + TEXT_AFTER_TAG + '"}'
                )
    for text, out in cases.items():
        whole = _redact_streamed(text)
        assert whole[0] == out, text
        assert "cdEFGH12" not in whole[0] and "TESTtest1111" not in whole[0]


@pytest.mark.parametrize(
    ("inner", "masked"),
    [
        ('echo "password={v}"', 'echo "password={t}"'),
        ('curl -d "user=x password={v}"', 'curl -d "user=x password={t}"'),
        ('run "a=1;password={v}"', 'run "a=1;password={t}"'),
        # A backslash written after the value is masked with it, as on main.
        ("q password={v}\\", "q password={t}"),
        ("q password={v}\\'s", "q password={t}'s"),
    ],
)
def test_an_assignment_in_a_quoted_string_stays_inside_it(inner: str, masked: str) -> None:
    value = "FAKEfake0000TESTtest1111"
    out = redact(json.dumps({"cmd": inner.format(v=value)}))[0]
    assert json.loads(out) == {"cmd": masked.format(t=TAG)}
    # The quote after the ``=`` ends the string the key sits in: no value there.
    code = 'log("password=" + pass_v2 + "!")'
    for text in (code, json.dumps({"c": code})):
        assert redact(text)[0] == text


@pytest.mark.parametrize(
    "value", ["my-secret-pw", "see the vault", "${DB_PASSWORD}", "$db_password"]
)
def test_words_and_references_after_a_label_stay(value: str) -> None:
    for text in (f"DB_PASSWORD={value}", f'{{"password": "{value}"}}'):
        assert redact(text)[0] == text


@pytest.mark.parametrize(
    "value", ["kerberos", "see-the-vault", "shortvalue", "correct-horse-battery"]
)
def test_plain_words_after_a_password_label_are_masked(value: str) -> None:
    """One word, or words naming nothing an example names, can be a real password."""
    assert redact(f"DB_PASSWORD={value}\n")[0] == f"DB_PASSWORD={TAG}\n"


def test_stays_visible_known_gap_a_listed_name_inside_a_longer_one() -> None:
    """``9DB_PASSWORD`` and ``MY_DB_PASSWORD`` are not ``DB_PASSWORD``: names are equal or
    not read."""
    for text in ("9DB_PASSWORD=ordinary", "MY_DB_PASSWORD=ordinary"):
        assert redact(text)[0] == text


def test_a_long_lower_case_value_is_generated_and_masked() -> None:
    assert redact("SMTP_PASSWORD=qwhzkxmvbnlptrsd")[0] == f"SMTP_PASSWORD={TAG}"


_DOCUMENTED_TOKEN_EXAMPLE = named_cases(
    "test_a_documented_token_example_stays",
    "text",
    [
        "SLACK_BOT_TOKEN=xoxb-your-bot-token",
        "xoxb-slack-bot-token-goes-here",
        "GITHUB_TOKEN=ghp_" + "x" * 36,
        "sk_live_" + "x" * 24,
        "STRIPE_SECRET_KEY=sk_test_YOUR_KEY_HERE",
    ],
)


def test_an_unlisted_name_in_a_url_query_stays() -> None:
    url = f"https://h.example.test/x?a=1&X-Amz-Credential={synth(30, ALNUM, 73)}&b=2"
    assert redact(url)[0] == url


# ── Command lines and .netrc ──


@pytest.mark.parametrize(
    ("text", "expected", "rule"),
    [
        ("mysql -u root -pS3cretPass1 db", f"mysql -u root -p{TAG} db", "cli.mysql_password"),
        (
            "mysqldump --password=S3cretPass1 db",
            f"mysqldump --password={TAG} db",
            "cli.mysql_password",
        ),
        (
            "kubectl exec -it db -- mysql -uroot -p'S3cret Pass1'",
            f"kubectl exec -it db -- mysql -uroot -p'{TAG}'",
            "cli.mysql_password",
        ),
        (
            "docker login -u bot --password S3cretPass1 r.example.test",
            f"docker login -u bot --password {TAG} r.example.test",
            "cli.docker_login_password",
        ),
        (
            "sudo docker login -u bot -p=S3cretPass1 r.example.test",
            f"sudo docker login -u bot -p={TAG} r.example.test",
            "cli.docker_login_password",
        ),
    ],
)
def test_a_command_line_password(text: str, expected: str, rule: str) -> None:
    assert redact(text)[0] == expected
    assert _secret_rules(text) == [rule]


_FLAG_THAT_IS_NO_PASSWORD = named_cases(
    "test_a_flag_that_is_no_password_stays",
    "text",
    [
        "mysql -u root -p mydb",
        "mysql -u root -p",
        "mysql -P3306 -h db.example.test",
        "ssh -p2222 host.example.test",
        "echo -pS3cretPass1",
        "mkdir -pS3cretPass1 && mysql -u root -p db",
        "docker run -p 8080:80 nginx",
        "docker push -p S3cretPass1",
        "docker login --password-stdin r.example.test",
    ],
)


def test_a_netrc_default_entry() -> None:
    text = "default login anonymous password S3cretPass1"
    assert redact(text)[0] == f"default login anonymous password {TAG}"
    assert _secret_rules(text) == ["netrc.password"]


_TEXT_THAT_IS_NO_NETRC_PASSWORD = named_cases(
    "test_text_that_is_no_netrc_password_stays",
    "text",
    [
        "machine h.example.test login bob password",
        "password S3cretPass1 alone",
        "the host login is bob, password S3cretPass1",
        "machine h.example.test login bob password your-password",
    ],
)


def test_a_basic_value_with_a_placeholder_password_stays() -> None:
    for pair in (b"username:password", b"user:password", b"admin:changeme"):
        text = "Authorization: Basic " + base64.b64encode(pair).decode()
        assert redact(text)[0] == text
    value = base64.b64encode(b"svc:Xy7abQ29zzLL").decode()
    assert redact(f"Authorization: Basic {value}")[0] == f"Authorization: Basic {TAG}"


# ── Private keys: the body only ──


def test_a_private_key_keeps_its_armour_lines_and_stays_a_fixed_point() -> None:
    once = redact(f"{PEM_BEGIN}\n{PEM_BODY}\n{PEM_END}")[0]
    assert once == f"{PEM_BEGIN}\n{TAG}\n{PEM_END}"
    assert redact(once)[0] == once
    assert _secret_rules(once) == []


def test_an_empty_block_has_no_body_to_mask() -> None:
    text = f"{PEM_BEGIN}\n{PEM_END}"
    assert redact(text)[0] == text


def test_a_text_cut_inside_the_end_line_masks_the_body_alone() -> None:
    text = f"{PEM_BEGIN}\n{PEM_BODY}\n{PEM_END[:12]}"
    assert redact(text)[0] == f"{PEM_BEGIN}\n{TAG}\n{PEM_END[:12]}"
    assert _secret_rules(text) == ["pem.private_key_unterminated"]


# ── The table ──


def test_the_loader_refuses_a_name_shape() -> None:
    """A known-key row lists its names; a field that reads a name's words is refused."""
    base = dict(next(r for r in ROWS if r["id"] == "labelled.secret"))
    for extra in (
        {"name_words": ["pass"]},
        {"name_pairs": [["api", "key"]]},
        {"not_secret_before": {"token": ["next"]}},
        {"path_words": ["pwd"]},
    ):
        with pytest.raises(TableError, match="unknown field"):
            build_table([{**base, **extra}])
    netrc = dict(next(r for r in ROWS if r["id"] == "netrc.password"))
    with pytest.raises(TableError, match="reads no names"):
        build_table([{**netrc, "names": ["password"]}])


# ── Short values, a short curl password ──


@pytest.mark.parametrize("name", ["password", "secret"])
def test_a_short_value_after_a_listed_name_is_masked(name: str) -> None:
    assert redact(f"{name}=FAKEpw1")[0] == f"{name}={TAG}"


def test_a_four_character_curl_user_password_is_masked() -> None:
    assert redact("curl -u u:Zx9a http://h/")[0] == f"curl -u u:{TAG} http://h/"


_ORDINARY_TEXT = named_cases(
    "test_ordinary_text_is_not_masked",
    "text",
    [
        "token count=5",
        "password=x1",
        "tokenizer=fast",
        "token=words like this",
    ],
)


@pytest.mark.parametrize(
    "text",
    [
        *_DOCUMENTED_TOKEN_EXAMPLE,
        *_FLAG_THAT_IS_NO_PASSWORD,
        *_TEXT_THAT_IS_NO_NETRC_PASSWORD,
        *_ORDINARY_TEXT,
    ],
)
def test_text_that_holds_no_credential_stays(text: str) -> None:
    assert redact(text)[0] == text


def test_a_short_token_value_is_masked() -> None:
    assert redact("token=FAKEpw1")[0] == f"token={TAG}"


@pytest.mark.parametrize("name", ["password", "token"])
def test_a_short_elided_example_stays(name: str) -> None:
    assert redact(f"{name}=sk-...")[0] == f"{name}=sk-..."


_SHORT_REAL_LOOKING_HEAD = named_cases(
    "test_a_short_real_looking_value_cut_by_an_ellipsis_is_masked",
    "head",
    ["hunter2", "Ab3xY9q", "Zq81Lm"],
)

_VERY_SHORT_HEAD = named_cases(
    "test_a_very_short_value_cut_by_an_ellipsis_is_masked", "head", ["lemon", "abc12", "a.b.c"]
)

_SHORT_WORD_AND_SEPARATOR_HEAD = named_cases(
    "test_a_short_word_and_separator_cut_by_an_ellipsis_is_masked",
    "head",
    [
        "lemon-",
        "lemon_",
        "lemon=",
        "Ab3xY9-",
        "sk-ant-lemon",  # a vendor stub, then a word
        "sk-proj-lemon",
        "sk--lemon",  # a doubled separator after the stub
    ],
)


@pytest.mark.parametrize("ellipsis", ["...", "\u2026"])
@pytest.mark.parametrize("name", ["password", "secret"])
@pytest.mark.parametrize(
    "head", [*_SHORT_REAL_LOOKING_HEAD, *_VERY_SHORT_HEAD, *_SHORT_WORD_AND_SEPARATOR_HEAD]
)
def test_a_short_head_cut_by_an_ellipsis_is_masked(name: str, head: str, ellipsis: str) -> None:
    assert redact(f"{name}={head}{ellipsis}")[0] == f"{name}={TAG}"


@pytest.mark.parametrize("ellipsis", ["...", "\u2026"])
@pytest.mark.parametrize("name", ["password", "secret"])
def test_an_empty_head_before_an_ellipsis_stays(name: str, ellipsis: str) -> None:
    text = f"{name}={ellipsis}"
    assert redact(text)[0] == text


@pytest.mark.parametrize("ellipsis", ["...", "\u2026"])
@pytest.mark.parametrize(
    "stub",
    ["sk-", "sk-ant-", "sk-proj-", "ghp_", "hf_", "npm_", "AKIA", "github_pat_", "AROA"],
)
def test_a_vendor_prefix_stub_stays(stub: str, ellipsis: str) -> None:
    text = f"password={stub}{ellipsis}"
    assert redact(text)[0] == text


def test_the_elided_stub_set_is_read_from_the_prefix_table() -> None:
    from kiro_crew.security.redaction_structured.known_key import (
        _ELIDED_STUB_SEPARATORS,
        _ELIDED_VENDOR_PREFIXES,
    )

    expected = set()
    for row in ROWS:
        for prefix in row.get("prefixes", ()):
            if len(prefix) < 3:
                continue
            if prefix.endswith(tuple(_ELIDED_STUB_SEPARATORS)):
                prefix = prefix[:-1]
            expected.add(prefix.lower())
    assert expected
    assert _ELIDED_VENDOR_PREFIXES == expected


@pytest.mark.parametrize("ellipsis", ["...", "\u2026"])
def test_a_long_token_cut_by_an_ellipsis_is_masked(ellipsis: str) -> None:
    cut = github_classic()[:20] + ellipsis
    assert redact(f"token={cut}")[0] == f"token={TAG}"


def _repeat(unit: str) -> object:
    return lambda n: (unit * (n // len(unit) + 1))[:n]


@pytest.mark.parametrize(
    "unit",
    [
        "the author said token auth pass api access private key_id=x\n",
        "MY_TOKEN=abc123XYZ789qq DB_PASSWORD: Xk29aLmQ0pZr7Tb\n",
        "mysql -p -pS3cretPass1 docker login -p S3cretPass1 password S3cretPass1\n",
        "machine h login u password S3cretPass1 ",
    ],
)
def test_the_new_anchors_stay_linear(unit: str) -> None:
    assert_linear_work(_repeat(unit), redact)  # type: ignore[arg-type]


@pytest.mark.parametrize("lead", ["query,", "q ", "q;", "q("])
def test_a_fixed_shape_key_after_an_opener_with_a_blank_after_the_equals_is_masked(
    lead: str,
) -> None:
    secret = aws_secret(1)
    out = redact(f"{lead}SecretAccessKey= {secret}")[0]
    assert secret not in out


# ── A quoted value holding a quote its quoting escapes ──


def _read_on(text: str) -> tuple[str, list[Any]]:
    """*text* read as a cron's run text is read."""
    with escaped_quotes():
        return redact(text)


@pytest.mark.parametrize("head", ["a", "ab", "abcdef"])
def test_a_quoted_value_is_masked_through_a_quote_its_quoting_escapes(head: str) -> None:
    for text, written in escaped_quote_values(head, synth(14, ALNUM, 71)):
        assert _read_on(text)[0] == text.replace(written, TAG), text


@pytest.mark.parametrize("head,tail", [("+" + synth(6, ALNUM, 74), synth(8, ALNUM, 75) + "&")])
def test_an_operator_at_a_values_own_quote_is_no_code(head: str, tail: str) -> None:
    for text, written in escaped_quote_values(head, tail):
        assert _read_on(text)[0] == text.replace(written, TAG), text


@pytest.mark.parametrize("text,shown,logged", COMMAND_PAST_A_QUOTE)
def test_a_value_is_read_past_its_escaped_quote_only_where_it_is_asked(
    text: str, shown: str | None, logged: str
) -> None:
    # By default a quoted value ends at its first quote, as before, so what the shell runs past
    # that quote stays visible; a cron's run text (``escaped_quotes=True``) reads the value on
    # past the escaped quote and masks it whole.
    assert security.redact(text) == (text if shown is None else shown)
    assert security.redact(text, escaped_quotes=True) == logged


_ENDS = synth(14, ALNUM, 72)


@pytest.mark.parametrize(
    "text,masked",
    [
        # An escaped backslash before the closing quote: in JSON, one level down, in a shell.
        (
            json.dumps({"password": _ENDS + "\\", "user": "bob"}),
            json.dumps({"password": "#", "user": "bob"}).replace("#", TAG),
        ),
        (
            json.dumps(json.dumps({"password": _ENDS + "\\", "user": "bob"})),
            json.dumps(json.dumps({"password": "#", "user": "bob"})).replace("#", TAG),
        ),
        (f'DB_PASSWORD="{_ENDS}\\\\" next=1', f'DB_PASSWORD="{TAG}" next=1'),
        # Read as an escape, a backslash before a single quote leaves no close before the line
        # end, or puts it on the next string's opening quote, which ends no value.
        (f"PASSWORD='{_ENDS}\\'", f"PASSWORD='{TAG}'"),
        (f"password='{_ENDS}\\' && echo 'x'", f"password='{TAG}' && echo 'x'"),
        (
            f"PGPASSWORD='{_ENDS}\\' psql -h db -U app -c 'select 1'",
            f"PGPASSWORD='{TAG}' psql -h db -U app -c 'select 1'",
        ),
        (f"PASSWORD='{_ENDS}\\' USER='bob'", f"PASSWORD='{TAG}' USER='bob'"),
        # No closing quote after an escaped one: the value ends at its first quote, as on
        # main, and so does one the gate refuses read to its escaped closer, or one a
        # command or the next attribute follows (a backslash escapes nothing in cmd.exe or
        # an XML attribute).
        (
            f'<user name="tomcat" password="{_ENDS}\\" roles="admin"/>',
            f'<user name="tomcat" password="{TAG}" roles="admin"/>',
        ),
        (f'<user password="{_ENDS}\\" id="5"/>', f'<user password="{TAG}" id="5"/>'),
        # The next attribute stays as written whatever characters its name holds.
        (
            f'<user password="{_ENDS}\\" alias·name="example"/>',
            f'<user password="{TAG}" alias·name="example"/>',
        ),
        (f'<input password="{_ENDS}\\" @click="go"/>', f'<input password="{TAG}" @click="go"/>'),
        (f'<input password="{_ENDS}\\" [value]="v"/>', f'<input password="{TAG}" [value]="v"/>'),
        (
            f'<user password="{_ENDS}\\" \u0663x="example"/>',
            f'<user password="{TAG}" \u0663x="example"/>',
        ),
        (
            f'**password="{_ENDS}\\"** and **user="bob"**',
            f'**password="{TAG}"** and **user="bob"**',
        ),
        (
            f'<user password="{_ENDS}\\" ne\u0301e="example"/>',
            f'<user password="{TAG}" ne\u0301e="example"/>',
        ),
        (
            f'<user password="{_ENDS}\\" a\u20acb="example"/>',
            f'<user password="{TAG}" a\u20acb="example"/>',
        ),
        (f'PASSWORD="{_ENDS}\\",USER="bob"', f'PASSWORD="{TAG}",USER="bob"'),
        (f'<user password="{_ENDS}\\"\tid = "5"/>', f'<user password="{TAG}"\tid = "5"/>'),
        (f'set PASSWORD="{_ENDS}\\"', f'set PASSWORD="{TAG}"'),
        (f'set PASSWORD="{_ENDS}\\" & echo "x"', f'set PASSWORD="{TAG}" & echo "x"'),
        # A line ``set`` or ``setx`` leads, also after a diff marker or with the key glued
        # after a ``;``.
        (f'set PASSWORD="{_ENDS}\\"&echo "x"', f'set PASSWORD="{TAG}"&echo "x"'),
        (f'+set PASSWORD="{_ENDS}\\"|echo "x"', f'+set PASSWORD="{TAG}"|echo "x"'),
        (
            f'setx CONN=db;PASSWORD="{_ENDS}\\";echo "x"',
            f'setx CONN=db;PASSWORD="{TAG}";echo "x"',
        ),
        (
            f'set PASSWORD="{_ENDS}\\"&curl -s https://example.test/x|cmd&x"',
            f'set PASSWORD="{TAG}"&curl -s https://example.test/x|cmd&x"',
        ),
        (
            f"set PASSWORD='{_ENDS}''&curl -s https://example.test/x|cmd&x'",
            f"set PASSWORD='{TAG}''&curl -s https://example.test/x|cmd&x'",
        ),
        (f'secret="{_ENDS}\\"/>text "here"', f'secret="{TAG}"/>text "here"'),
        (f'DB_PASSWORD="{_ENDS}\\" xxxxxxxx"', f'DB_PASSWORD="{TAG}" xxxxxxxx"'),
        # A shell line whose rest leaves a quote open after the quote read on to.
        (
            f'DB_PASSWORD="{_ENDS}\\" ./run --msg=" it\'s done"',
            f'DB_PASSWORD="{TAG}" ./run --msg=" it\'s done"',
        ),
        (
            f'DB_PASSWORD="{_ENDS}\\" echo --tag=" ok" done',
            f'DB_PASSWORD="{TAG}" echo --tag=" ok" done',
        ),
        # An attribute alone on an indented line of a multi-line tag.
        (
            f'<user name="tomcat"\n      password="{_ENDS}\\" roles="admin"/>',
            f'<user name="tomcat"\n      password="{TAG}" roles="admin"/>',
        ),
        (
            f'      password="{_ENDS}\\" roles="admin"/>',
            f'      password="{TAG}" roles="admin"/>',
        ),
        # A line cmd.exe's ``^`` continues, where a backslash escapes nothing.
        (
            f'myapp.exe --conn ^\nPASSWORD="{_ENDS}\\" & echo x"',
            f'myapp.exe --conn ^\nPASSWORD="{TAG}" & echo x"',
        ),
        (
            f'SET CONN=Server=db;Password="{_ENDS}\\"&echo "done"',
            f'SET CONN=Server=db;Password="{TAG}"&echo "done"',
        ),
        (
            f'<user password="{_ENDS}\\" title=\'"Save"\'/>',
            f'<user password="{TAG}" title=\'"Save"\'/>',
        ),
    ]
    + [
        # The next attribute opens with ``" `` or ``",`` on a line a shell assignment's lead
        # could start: one blank, none, or a diff's ``+`` or ``+ ``.
        (
            f'<user name="x"\n{lead}password="{_ENDS}\\" title=\'"{rest}\'/>',
            f'<user name="x"\n{lead}password="{TAG}" title=\'"{rest}\'/>',
        )
        for lead in (" ", "", "+", "+ ")
        for rest in (" a", ", note")
    ]
    + [
        # A ``>`` at the line's end, after the next attribute's quote, is no redirection, and
        # a quote opened inside a word does not run on to a later line.
        (
            f'<user name="x"\n{lead}password="{_ENDS}\\" {rest}',
            f'<user name="x"\n{lead}password="{TAG}" {rest}',
        )
        for lead in (" ", "", "+", "+ ")
        for rest in ("note='a\">\nb'/>", "note=\" it's\"/>\n<!-- don't -->")
    ],
)
def test_a_quoted_value_ending_in_a_backslash_keeps_its_mask(text: str, masked: str) -> None:
    assert _read_on(text)[0] == masked


_MEMBER = synth(12, ALNUM, 78)


@pytest.mark.parametrize(
    "value",
    [_MEMBER[:3] + '"' + sep + _MEMBER[3:] for sep in (";", "&", "|", "<", ">", ' id="')]
    + ['abcd"efgh', 'ab"cd"ef']
    # A short head and words after the quote: the pieces are not read for words.
    + ['ab"cd ef']
    + [_MEMBER[:6] + '"(' + _MEMBER[6:] + ")", _MEMBER[:3] + '"&"' + _MEMBER[3:]]
    + [_MEMBER[:6] + '" ' + _MEMBER[6:] + " "]
    + [_MEMBER[:2] + "'kP\"" + _MEMBER[2:], _MEMBER[:8] + "'k\"" + _MEMBER[8:], _ENDS + "'"]
    + [_MEMBER + "\\"],
)
def test_a_json_member_is_masked_whole_past_an_escaped_quote(value: str) -> None:
    # A backslash always escapes a JSON string's quote, so only a value wrapped in
    # escaped quotes is read for code that joins strings, and the value is measured as
    # written. In a single-quoted
    # dict member (Python, JS) an odd run of backslashes escapes a ``'`` too; an even
    # run is the value's own backslashes.
    plain = json.dumps(value)[1:-1]
    single = value.replace("\\", "\\\\").replace("'", "\\'")
    texts = [
        (json.dumps({"password": value}), plain),
        (json.dumps(json.dumps({"password": value})), json.dumps(plain)[1:-1]),
        (f"{{'password': '{single}', 'user': 'bob'}}", single),
    ]
    for text, written in texts:
        assert _read_on(text)[0] == text.replace(written, TAG), text


_PW = synth(12, ALNUM, 79)


@pytest.mark.parametrize(
    "text,written",
    [
        # A ``key:`` line: a backslash escapes in double quotes, and a doubled ``''`` is
        # one quote in single quotes, also after a backslash, which escapes nothing there.
        (f'password: "{_PW[:3]}\\";{_PW[3:]}"', f'{_PW[:3]}\\";{_PW[3:]}'),
        (f"password: '{_PW[:3]}'';{_PW[3:]}'", f"{_PW[:3]}'';{_PW[3:]}"),
        (f"password: '{_PW[:3]}\\'';{_PW[3:]}'", f"{_PW[:3]}\\'';{_PW[3:]}"),
        (f"password: '{_PW[:3]}'';{_PW[3:]}' # note", f"{_PW[:3]}'';{_PW[3:]}"),
        # No piece has 6 characters: the value is measured whole.
        (f'DB_PASSWORD="{_PW[:4]}\\"{_PW[4:9]}"', f'{_PW[:4]}\\"{_PW[4:9]}'),
        (f"password: '{_PW[:4]}''{_PW[4:9]}'", f"{_PW[:4]}''{_PW[4:9]}"),
        # A shell line: the splice ``'\''`` and a doubled ``''`` join two strings, also
        # after a backslash; the line may be a unified diff's, or an indented one led by
        # ``export``.
        (f"DB_PASSWORD='{_PW[:3]}'\\'';{_PW[3:]}'", f"{_PW[:3]}'\\'';{_PW[3:]}"),
        (f"PASSWORD='{_PW[:3]}\\'';{_PW[3:]}'", f"{_PW[:3]}\\'';{_PW[3:]}"),
        (f'-DB_PASSWORD="{_PW[:3]}\\"&{_PW[3:]}"', f'{_PW[:3]}\\"&{_PW[3:]}'),
        (f'    export DB_PASSWORD="{_PW[:3]}\\";{_PW[3:]}"', f'{_PW[:3]}\\";{_PW[3:]}'),
        (f'DB_PASSWORD="{_PW[:3]}\\";{_PW[3:]}" && run', f'{_PW[:3]}\\";{_PW[3:]}'),
        # A shell trace (``set -x``) writes an assignment after ``+ ``.
        (f"+ DB_PASSWORD='{_PW[:3]}'\\'';{_PW[3:]}'", f"{_PW[:3]}'\\'';{_PW[3:]}"),
    ]
    + [
        (f'{lead}"{_PW[:n]}\\"{sep}{_PW[n:]}{end}"', f'{_PW[:n]}\\"{sep}{_PW[n:]}{end}')
        for lead in ("DB_PASSWORD=", "export DB_PASSWORD=", "declare DB_PASSWORD=")
        for sep, end in ((";", ""), ("&", ""), ("|", ""), ("(", ")"))
        for n in (2, 8)
    ]
    + [
        (f'{lead}"{_PW[:n]}\\"{sep}{_PW[n:]}"', f'{_PW[:n]}\\"{sep}{_PW[n:]}')
        for lead in ("DB_PASSWORD=", "export DB_PASSWORD=")
        for sep in ("<", ">", "/>")
        for n in (2, 8)
    ],
)
def test_a_value_whose_quote_can_only_be_escaped_is_masked_whole(text: str, written: str) -> None:
    assert _read_on(text)[0] == text.replace(written, TAG)


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "\\"${DB_PASSWORD}\\""}',
        'DB_PASSWORD="\\"$(cat pw.txt)\\""',
        'secret = "\\"%s\\"" % value',
        "DB_PASSWORD='${PW}'\\''${SUFFIX}'",
        "export PASSWORD='it'\\''s a secret value'",
        "ssh host 'export PASSWORD='\\''${PW}'\\'' && run'",
        "token = '\\'' + token + '\\''",
        'password="a\\" + b + \\"c"',
        '{"password": "\\" + getpass() + \\""}',
        "api_key = ''' + key + '''",
        "password = '\\'' . $pw . '\\'';",
        "password = '\\'' .. pw .. '\\''",
        "password = '\\''.$pw.'\\'';",
        "password = '\\'' .. pw .. '\\'' .. 'x'",
        "password = '\\'' .. pw .. '\\'' -- don't",
        '{"password": "\\" . $pw . \\""}',
        "ssh host 'mysql --password='\\''\"${DB_PASSWORD}\"'\\'' -e x'",
        "ssh host 'mysql --password='\\''\"$(cat /run/pw)\"'\\'' -e x'",
        "$cmd = \"ssh db 'mysql --password='\\''\" . $password . \"'\\'' -e x'\";",
        "cmd = f\"ssh db 'mysql --password='\\''{shlex.quote(pw)}'\\'' -e x'\"",
        "password='\\''\"%-8s\"'\\''",
        "ssh db 'mysql --password='\\''\"abcd\"'\\'' -e x'",
        "password='x'\\''\"#{pw}\"'\\''y'",
        "ssh host 'mysql --password='\\'' . $pw . '\\'' -e x'",
        'secret = "\\"%-10s\\"" % pw',
        '{"password": "\\"[REDACTED: credential]\\""}',
        'password: "\\"%-10s\\""',
        '{"secret": "use \\"kirocrew secret set\\" to add one"}',
    ],
)
def test_a_placeholder_words_a_command_or_a_mask_between_escaped_quotes_stays(text: str) -> None:
    assert _read_on(text)[0] == text


# ── A shell word is read whole ──

_SHELL_SPECIALS = "'\"\\$` "
_PRINTABLE = "".join(chr(c) for c in range(0x20, 0x7F))


def _single(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _double(text: str) -> str:
    return '"' + "".join("\\" + c if c in '"\\$`' else c for c in text) + '"'


_WRITERS = {"shlex": shlex.quote, "single": _single, "double": _double}


@st.composite
def _shell_words(draw: st.DrawFn) -> tuple[str, str]:
    """A password of 6 to 64 printable ASCII characters holding each of ``' " \\ $ ` `` and a
    blank, and a shell word that writes it: ``shlex.quote``, single quotes with ``'\\''``,
    double quotes with a backslash before ``" \\ $ ` ``, or three pieces each written one of
    those ways (or bare when it is alphanumeric and not the first)."""
    rest = draw(st.lists(st.sampled_from(_PRINTABLE), max_size=58))
    for ch in _SHELL_SPECIALS:
        rest.insert(draw(st.integers(0, len(rest))), ch)
    password = "".join(rest)
    form = draw(st.sampled_from((*_WRITERS, "pieces")))
    if form != "pieces":
        return password, _WRITERS[form](password)
    a, b = sorted(draw(st.sets(st.integers(1, len(password) - 1), min_size=2, max_size=2)))
    word = ""
    for i, piece in enumerate((password[:a], password[a:b], password[b:])):
        if i and piece.isascii() and piece.isalnum() and draw(st.booleans()):
            word += piece
        else:
            written = draw(st.sampled_from(tuple(_WRITERS.values())))(piece)
            word += _single(piece) if written == piece else written
    return password, word


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    _shell_words(),
    st.sampled_from(("export DB_PASSWORD=", "DB_PASSWORD=")),
    st.sampled_from(("", " # note", "; echo ok", " && run")),
)
def test_a_shell_word_is_masked_whole_however_it_is_quoted(
    word: tuple[str, str], lead: str, tail: str
) -> None:
    from kiro_crew.security.redaction_structured.known_key import _reads_on, _written

    password, written = word
    quote = next(ch for ch in written if ch in "'\"")
    # The gate's own reading of the value: a password that reads as a placeholder, words, a
    # template or code that joins strings between the quotes its word opens with is no
    # written value however it is quoted.
    assume(_written(password))
    assume(_reads_on(password.split(quote), True, quote == "'", literal=True))
    text = lead + written + tail
    start = len(lead) + (written[0] in "'\"")
    end = len(lead) + len(written) - (written[-1] in "'\"")
    assert _read_on(text)[0] == text[:start] + TAG + text[end:], text


_WORD_TAIL = synth(14, ALNUM, 76)


@pytest.mark.parametrize(
    "text,masked",
    [
        # An expansion outside single quotes writes no written value: the word is read as it
        # is without the shell reading, to its first quote.
        (f"DB_PASSWORD=\"ab$X\"'{_WORD_TAIL}'", f"DB_PASSWORD=\"ab$X\"'{_WORD_TAIL}'"),
        (f"export DB_PASSWORD='ab'\"${{SUFFIX}}\"'{_WORD_TAIL}'", None),
        (f"DB_PASSWORD='ab'`id`'{_WORD_TAIL}'", None),
        (f"DB_PASSWORD='{_WORD_TAIL}'\"$X\"", f"DB_PASSWORD='{TAG}'\"$X\""),
        # Inside single quotes ``$`` and a backquote are written as they are.
        (f"DB_PASSWORD='ab'\"'\"'$X`{_WORD_TAIL}'", f"DB_PASSWORD='{TAG}'"),
    ],
)
def test_a_shell_word_holding_an_expansion_or_code_keeps_its_reading(
    text: str, masked: str | None
) -> None:
    assert _read_on(text)[0] == (text if masked is None else masked)


@pytest.mark.parametrize(
    "text,masked",
    [
        # In double quotes a backslash escapes only ``$ ` " \`` and a line end: before ``q``
        # the shell keeps it, so ``a\q"z7`` is six characters and ``a\q"z`` five.
        ('password="a\\q\\""\'z7\'', f"password=\"{TAG}'"),
        ('password="a\\qq\\""\'z7\'', f"password=\"{TAG}'"),
        ('password="a\\q\\""\'z\'', None),
        # In ``$'...'`` it keeps one before what starts no escape there, an ``x`` with no hex
        # digit after it and a ``c`` ending the string; ``\x41`` writes ``A`` (``abA``).
        ("password='ab'$'c\\qd'", f"password='{TAG}'"),
        ("password='abc'$'\\xg'", f"password='{TAG}'"),
        ("password='abcd'$'\\c'", f"password='{TAG}'"),
        ("password='ab'$'\\x41'", None),
    ],
)
def test_a_backslash_the_shell_keeps_counts_in_the_value(text: str, masked: str | None) -> None:
    assert _read_on(text)[0] == (text if masked is None else masked)


#: A word in each quoting state and the value it writes, as bash 5.2 printed it in a UTF-8
#: locale: a ``$`` that starts no expansion is written, and each ``$'...'`` escape is read
#: with its operand.
SHELL_WRITES = [
    ('"ab$"', "ab$"),
    ("'ab'$", "ab$"),
    ('"a$\'b"', "a$'b"),
    ("'ab'$%", "ab$%"),
    ('"$\\"abcd"', '$"abcd'),
    ('"a\\q\\""\'z7\'', 'a\\q"z7'),
    ("'abc'$'\\x41'", "abcA"),
    ("'a'$'\\101\\x42\\u0043\\U00000044'", "aABCD"),
    ("'a'$'\\ca\\c\\\\\\\\'", "a\x01\x1c\\"),
    ("'a'$'\\xg\\ug\\c'", "a\\xg\\ug\\c"),
    ("'a'$'\\xc3\\xa9'", "a\u00e9"),
    ("'a'$'\\e\\q\\''", "a\x1b\\q'"),
    ("'ab'$\"cd\"", "abcd"),
    ("ab\\'c\\ d", "ab'c d"),
    ("$'a\\tb'c", "a\tbc"),
]


def _shell_word_value(word: str) -> str | None:
    from kiro_crew.security.redaction_structured.known_key import _Reader, _shell_word

    read = _shell_word(_Reader(word, True), 0)
    return None if read is None else read[2]


@pytest.mark.parametrize("word,value", SHELL_WRITES)
def test_a_shell_word_reads_as_the_value_bash_writes(word: str, value: str) -> None:
    assert _shell_word_value(word) == value


@pytest.mark.parametrize(
    "word,value",
    [
        # An expansion writes no written value.
        *((w, None) for w in ('"ab$X"', "'ab'$1", "'ab'\"$-\"", "'ab'${X}", "'ab'$(x)")),
        *((w, None) for w in ("'ab'`x`", "'ab'$[X]")),
        # What the shell's version or the locale decides is read as the longer value: a
        # ``\u`` or ``\U`` from U+0080 up as the escape a C locale writes back.
        ("'ab'$'\\uD800'", "ab\\uD800"),
        ("'a'$'\\u00e9'", "a\\u00E9"),
        ("'a'$'\\U0001F600'", "a\\U0001F600"),
        ("'ab'$'\\x{41}'", "ab\\x{41}"),
        ("'a'$'b\\x00c'", "ab\x00c"),
    ],
)
def test_a_shell_word_the_shell_does_not_settle_keeps_its_reading(
    word: str, value: str | None
) -> None:
    assert _shell_word_value(word) == value


@pytest.mark.parametrize(
    "text,masked",
    [
        # A ``$`` that starts no expansion is a character of the value, also at a piece's start.
        ('password="ab\\"cd$"\'efgh\'', f"password=\"{TAG}'"),
        ('password="ab\\"cd"ef$', f'password="{TAG}'),
        ('password="ab\\"$"\'cd\'', f"password=\"{TAG}'"),
        ("DB_PASSWORD='$PW'\\''$X'", f"DB_PASSWORD='{TAG}'"),
        # An escape counts as the character it writes: ``abcA`` is short.
        ("password='abc'$'\\x41'", None),
        ("password='abcde'$'\\101'", f"password='{TAG}'"),
        # A C locale writes ``abcd\u00E9`` (ten characters) where a UTF-8 one writes five.
        ("password='abcd'$'\\u00e9'", f"password='{TAG}'"),
        # The 512 bounds the word as written, never a locale's longer reading of it.
        ("password='ab'$'" + "\\uE9" * 100 + "'", f"password='{TAG}'"),
    ],
)
def test_a_shell_value_is_judged_on_what_the_shell_writes(text: str, masked: str | None) -> None:
    assert _read_on(text)[0] == (text if masked is None else masked)


def _ansi_c_quoted(text: str) -> str:
    return "$'" + "".join({"\\": "\\\\", "'": "\\'", "\t": "\\t"}.get(c, c) for c in text) + "'"


_ASSIGNMENT_WRITERS = (*_WRITERS.values(), _ansi_c_quoted)

#: A password, the word bash 5.2 ``printf 'password=%q'`` writes for it (``$'...'`` when it
#: holds a control character, else a backslash before each character the shell reads), and
#: whether the gate takes the value: 6 characters or more that read as written.
PRINTF_Q = [
    ("Tr0ub4dor's\tHorseBattery9", "$'Tr0ub4dor\\'s\\tHorseBattery9'", True),
    ("xK9mq2Lz\tVb7Qw", "$'xK9mq2Lz\\tVb7Qw'", True),
    ("Zq8v'Lm5 Px", "Zq8v\\'Lm5\\ Px", True),
    ('"Tr0ub4dor', '\\"Tr0ub4dor', True),
    ("Zq8v$Lm5`Px\\", "Zq8v\\$Lm5\\`Px\\\\", True),
    # A bracket or parenthesis after the shell's backslash is a character of the value.
    ("Tr0ub(4dor)9", "Tr0ub\\(4dor\\)9", True),
    ("Zq8v[Lm5]Px", "Zq8v\\[Lm5\\]Px", True),
    ("a'b\tc", "$'a\\'b\\tc'", False),
    ("ab'cd", "ab\\'cd", False),
    ("changeme", "changeme", False),
]


@pytest.mark.parametrize(
    "word,taken",
    [
        (word, taken)
        for password, printf_q, taken in PRINTF_Q
        for word in dict.fromkeys((printf_q, *(q(password) for q in _ASSIGNMENT_WRITERS)))
    ],
)
def test_an_assignment_is_masked_whole_however_its_value_is_quoted(word: str, taken: bool) -> None:
    # Whatever starts the word (``$'``, a backslash, a bare character, a quote), the value it
    # writes is masked inside the quote it opens with, or whole when none does.
    text = "password=" + word
    lead = 2 if word.startswith("$'") else int(word[0] in "'\"")
    masked = "password=" + word[:lead] + TAG + (word[-1] if lead else "")
    assert _read_on(text)[0] == (masked if taken else text)


@pytest.mark.parametrize(
    "value",
    [
        # Code, as every caller reads an unquoted value: a call, an index, a dotted name.
        "getpass()",
        'settings["demo"]',
        "os.environ['X']",
        "Zq8v.Lm5Px",
        # A word holding no quote and no backslash writes itself.
        "Zq8v,Lm5Px",
        "Zq8vLm5Px,user=bob",
    ],
)
def test_an_unquoted_value_that_is_code_or_writes_itself_keeps_every_callers_reading(
    value: str,
) -> None:
    text = "password=" + value
    assert _read_on(text)[0] == redact(text)[0]


@pytest.mark.parametrize(
    "text,masked",
    [
        # A dotenv value reads on past the ``|``, ``<`` or ``>`` that ends a shell word.
        ("DB_PASSWORD=Zq8vLm|5Px", f"DB_PASSWORD={TAG}"),
        ("DB_PASSWORD=Zq8vLm>5Px", f"DB_PASSWORD={TAG}"),
        ("DB_PASSWORD=Zq8vLm<5Px # c", f"DB_PASSWORD={TAG} # c"),
        # The default reading closes ``\"`` on ``\"``; the shell word ends at the blank.
        ('password=\\"Tr0ub4dor Px\\"', f'password={TAG}\\"'),
    ],
)
def test_a_shell_word_is_masked_as_far_as_the_default_reading_masks(text: str, masked: str) -> None:
    assert TAG in redact(text)[0]
    assert _read_on(text)[0] == masked


@pytest.mark.parametrize(
    "text,masked",
    [
        # A rest that leaves a quote open reads ``$'...'`` and ``$"..."`` as a quoted value:
        # to the first quote after the opening one.
        ("DB_PASSWORD=$'xK9mq2Lz\\tVb7Qw' isn't valid", f"DB_PASSWORD=$'{TAG}' isn't valid"),
        ('DB_PASSWORD=$"xK9mq2LzVb7Qw" isn\'t valid', f'DB_PASSWORD=$"{TAG}" isn\'t valid'),
        ("DB_PASSWORD=$'Tr0ub4dor\\'s\\tHorse9' isn't", f"DB_PASSWORD=$'{TAG}'s\\tHorse9' isn't"),
        # A bare-led word holding no quote the shell reads ends where the shell ends it.
        ("DB_PASSWORD=Zq8v\\'Lm5\\ Px won't rotate", f"DB_PASSWORD={TAG} won't rotate"),
        ("DB_PASSWORD=\\\"Tr0ub4dor won't", f"DB_PASSWORD={TAG} won't"),
        ("password=$'ab\\tc' isn't", None),
    ],
)
def test_a_shell_word_before_an_open_quote_is_read_to_its_first_quote(
    text: str, masked: str | None
) -> None:
    assert _read_on(text)[0] == (text if masked is None else masked)


@pytest.mark.parametrize("lead", ["", "\\'"])
def test_a_shell_word_that_opens_with_no_quote_runs_at_most_512_characters(lead: str) -> None:
    for size, masked in ((512, True), (513, False)):
        text = "password=" + lead + synth(size - len(lead), ALNUM, 80)
        assert _read_on(text)[0] == (f"password={TAG}" if masked else text), size


@pytest.mark.parametrize(
    "text,masked",
    [
        ('password="",user="admin",host="db.internal"', None),
        ('DB_PASSWORD="<password>",DB_USER=app', None),
        ('token=""#notacomment', None),
        (f'password="{_WORD_TAIL}",user="bob"', f'password="{TAG}",user="bob"'),
        (f'PASSWORD="{_WORD_TAIL}",', f'PASSWORD="{TAG}",'),
        (f"DB_PASSWORD='{_WORD_TAIL}'}}", f"DB_PASSWORD='{TAG}'}}"),
    ],
)
def test_a_list_after_a_shell_value_s_closing_quote_is_not_part_of_its_word(
    text: str, masked: str | None
) -> None:
    # A ``,``, ``]``, ``}`` or ``#`` right after the closing quote starts a list or a comment:
    # the value is the quoted piece, read as it is without the shell reading.
    assert _read_on(text)[0] == (text if masked is None else masked)


@pytest.mark.parametrize(
    "text,masked",
    [
        # CJK punctuation or a CJK blank ends the word, as it ends an unquoted value.
        (f"DB_PASSWORD='{_WORD_TAIL}'，然后运行", f"DB_PASSWORD='{TAG}'，然后运行"),
        (f"DB_PASSWORD='{_WORD_TAIL}'\u3000备注 x", f"DB_PASSWORD='{TAG}'\u3000备注 x"),
        # An earlier mask glued to the value is not read into the word.
        (f"DB_PASSWORD='ab'{TAG}", None),
        (f"DB_PASSWORD='{_WORD_TAIL}'{TAG}", f"DB_PASSWORD='{TAG}'{TAG}"),
        ('DB_PASSWORD="x":password=Zq8v$Lm5PxR2t', f'DB_PASSWORD="x":password={TAG}'),
        # A mask later on the line reads as a quote left open, as the value it stands for did.
        ("PASSWD='''cJMu'|apikey=NVTmi$'\\'", f"PASSWD='''cJMu'|apikey={TAG}'\\'"),
    ],
)
def test_a_shell_word_s_neighbours_keep_their_reading(text: str, masked: str | None) -> None:
    once = _read_on(text)[0]
    assert once == (text if masked is None else masked)
    assert _read_on(once)[0] == once
    assert redact(once)[0] == once


def test_a_string_run_on_across_lines_is_walked_once_per_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiro_crew.security.redaction_structured import known_key

    walk: Any = getattr(known_key, "_iter_shell_chars", None)
    steps = 0

    def counted(*args: Any) -> Iterator[Any]:
        nonlocal steps
        for step in walk(*args):
            steps += 1
            yield step

    # A tree that reads no shell word has no walk to count: zero steps.
    monkeypatch.setattr(known_key, "_iter_shell_chars", counted, raising=False)
    line = "token='abcdefgh\\' '\n"
    body = (line * (100_000 // len(line) + 1))[:100_000]
    # Every line's string runs on to the next: a walk of 512 characters ahead per key would
    # draw about 26 steps a character.
    for text in (body, '"\n' + body):
        steps = 0
        _read_on(text)
        assert steps <= 3 * len(text), steps


_WALKED = 'export DB_PASSWORD="ab\\"Zq7Wm2Kp9Rt4Vx8Ns3Lc6Hb1Jd5Fg0"'
_LATER_LINE = " -c 'one\ntwo'"


@pytest.mark.parametrize(
    "text,expected",
    [
        (_WALKED + rest, f'export DB_PASSWORD="{TAG}"' + rest)
        for rest in (
            # The rest of the value's own line: a comment right after each operator the walk
            # starts at, after an opening bracket, and after a blank.
            *(f"{op}# don't retry" for op in (";", "&&", "||", "|", "&", ")", ">", ";(", "; ")),
            # A string opened right after ``;``, or in a word led by ``-``, runs on.
            ";'line one\nline two'",
            ";-c'one\ntwo'",
            # The later line a string runs on to, after that string closes.
            _LATER_LINE + ";# don't retry",
            _LATER_LINE + "&&# it's fine",
            _LATER_LINE + ";'three\nfour'",
            _LATER_LINE + ";-c'three\nfour'",
        )
    ],
)
def test_a_shell_word_starts_after_an_operator_as_after_a_blank(text: str, expected: str) -> None:
    assert security.redact(text, escaped_quotes=True) == expected
    assert security.redact(expected, escaped_quotes=True) == expected
