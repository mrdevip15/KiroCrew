"""An app kind's facts and line fit the card and a channel prompt by showing fewer names.

What is pinned: a check that answers two lists of 20 long paths gives facts the
``owner.action`` card accepts (its 4096-character cap) with every list's count and digest
and the fingerprint of the full answer kept, and a line that fits Discord's prompt with
every fact label and count still in it.
"""

from __future__ import annotations

from kiro_crew.apps import owner_actions_manifest as block_mod
from kiro_crew.change_card_owner_action import _small
from kiro_crew.owner_actions import app_kinds

KIND = {
    "name": "tree.sweep",
    "verb": "discard",
    "object": "two sets of files",
    "risk": "high",
    "route": "/owner-actions/sweep",
    "args": [],
    "facts": ["staged", "untracked"],
}


def _decl():
    block = block_mod.parse({"kinds": ["tree.sweep"], "own": [KIND]})
    assert block.errors == ()
    return block.app_kind("tree.sweep")


def _body() -> dict:
    def paths(tag: str) -> list[str]:
        return [f"src/{tag}/{i:02d}/" + "p" * (110 - len(f"src/{tag}/{i:02d}/")) for i in range(20)]

    return {"facts": {"staged": paths("staged"), "untracked": paths("untrack")}}


def test_two_long_lists_fit_the_card_with_every_count_and_digest() -> None:
    decl, body = _decl(), _body()
    facts = app_kinds.facts_of(decl, body)

    assert _small(facts, "facts") == facts, "the card must accept the facts, not refuse them"
    for name in ("staged", "untracked"):
        full = app_kinds._list_fact(body["facts"][name])
        assert facts[name]["count"] == 20 and facts[name]["digest"] == full["digest"]
        assert 0 < len(facts[name]["names"]) < 20
        assert facts[name]["names"] == full["names"][: len(facts[name]["names"])]
    assert len(facts[app_kinds.FINGERPRINT]) == 32


def test_the_line_fits_a_channel_prompt_with_every_label_and_count() -> None:
    decl = _decl()
    raw = {
        name: {"names": [f"{name}/" + "q" * 110 for _ in range(20)], "count": 20, "digest": "d"}
        for name in decl.facts
    }
    line = app_kinds.line_of(decl, raw, "Fleet")

    assert len(line) <= app_kinds.MAX_LINE_CHARS
    assert "staged: " in line and "untracked: " in line
    assert line.count("(20 in all)") == 2
    assert len(raw["staged"]["names"]) == 20, "the stored facts are not changed"
