"""Whether a restored ``mcp.json`` server is the one this install already has.

A restore switches the servers of an archive off, except one that is already here
unchanged. Equal settings are not enough for that: a Replace also swaps the files of the
data home, so an entry that starts a script there would run the archive's script.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

from kiro_crew.mcp_cleanup import mcp_entry_is_muted
from kiro_crew.user_json import load_user_json_object, strict_json_equal

#: What separates two paths or words inside one string of an entry (``bash -c "cd x && y"``).
_WORD_BREAK = re.compile(r"""[\s"'=,;|&()<>]+""")

#: A commented document up to and including the brace that opens it.
_OPENING = re.compile(r"\ufeff?(?:\s|//[^\r\n]*|/\*.*?\*/)*\{", re.DOTALL)


def live_mcp_document(path: Path | None) -> dict[str, object]:
    """This install's ``mcp.json`` for the comparison; one nobody can read has no servers."""
    if path is None:
        return {}
    try:
        return load_user_json_object(path)
    except RecursionError:
        return {}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _names_home(entry: dict[str, object], home: Path, workspaces: tuple[Path, ...]) -> bool:
    """Whether *entry* names a file or folder in the data home *home*.

    A relative name counts when one of *workspaces* has it, since a server without its own
    folder starts in the workspace; so does the first part of a dotted module name.

    It recognises paths that stand in the entry's own settings. A program outside the data
    home that finds such a file by itself is not recognised.
    """
    roots = {os.path.normcase(str(home)), os.path.normcase(os.path.realpath(home))}
    for text in _strings({key: value for key, value in entry.items() if key != "url"}):
        expanded = os.path.normcase(os.path.expandvars(text))
        if any(root in expanded for root in roots):
            return True
        for word in _WORD_BREAK.split(os.path.expandvars(text)):
            if not word:
                continue
            path = os.path.expanduser(word)
            try:
                if os.path.isabs(path):
                    real = os.path.normcase(os.path.realpath(path))
                    if any(real == root or real.startswith(root + os.sep) for root in roots):
                        return True
                    continue
                stem = word.split(".")[0]
                names = {word, *((stem, stem + ".py") if stem else ())}
                if any(os.path.lexists(space / name) for space in workspaces for name in names):
                    return True
            except ValueError:  # a NUL in the text: no path, and nothing to vouch for
                return True
    return False


def is_unchanged(mine: object, theirs: dict[str, object], live_home: Path, staged: Path) -> bool:
    """Whether the archive's entry *theirs* is this install's *mine*, on or off aside.

    Every setting has to be equal, types included, and the entry must not name anything in
    the data home *live_home*, whose files the restore replaces with those under *staged*.
    """
    if not isinstance(mine, dict):
        return False
    a, b = ({k: v for k, v in entry.items() if k != "disabled"} for entry in (mine, theirs))
    workspaces = (live_home / "workspace", staged / "workspace")
    return strict_json_equal(a, b) and not _names_home(theirs, live_home, workspaces)


def same_switch(mine: object, theirs: object) -> bool:
    """Whether both entries are on, or both are off, as the launch reads them."""
    return mcp_entry_is_muted(mine) == mcp_entry_is_muted(theirs)


def with_member(text: str, key: str, value: object) -> str:
    """*text*, a commented JSON object with other members, with *key* put in first.

    The one edit that needs no rewrite, so every comment stays.
    """
    opening = _OPENING.match(text)
    if opening is None:
        return text
    member = f"\n  {json.dumps(key)}: {json.dumps(value)},"
    return text[: opening.end()] + member + text[opening.end() :]
