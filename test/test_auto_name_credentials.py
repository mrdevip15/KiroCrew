"""A run name is chosen from the spec with its credentials already taken out."""

from __future__ import annotations

from redaction_structured_cases import PEM_BEGIN, PEM_BODY, PEM_END

from kiro_crew.task_planner import DEFAULT_RUN_NAME, auto_name
from kiro_crew.testing.synthetic_credentials import github_classic


def test_a_private_key_line_is_not_a_run_name() -> None:
    spec = f"{PEM_BEGIN}\n{PEM_BODY}\n{PEM_END}\nrotate the deploy key\n"
    name = auto_name(spec)
    assert all(line[:12] not in name for line in PEM_BODY.split("\n"))
    assert name == "rotate the deploy key"


def test_a_key_with_no_end_leaves_the_default_name() -> None:
    assert auto_name(f"{PEM_BEGIN}\n{PEM_BODY}\n") == DEFAULT_RUN_NAME


def test_a_token_heading_names_nothing_of_the_token() -> None:
    token = github_classic()
    name = auto_name(f"# Task: use {token} to publish\n")
    assert token[:12] not in name and name


def test_a_long_public_link_as_heading_still_names_the_run() -> None:
    url = "https://docs.example.com/guides/" + "section/" * 20 + "index.html"
    assert auto_name(f"# {url}\nmore\n") == url[:60]


def test_a_long_hyphenated_file_name_heading_names_the_run() -> None:
    title = "-".join(["release", "notes", "draft"] * 8) + ".md"
    assert auto_name(f"# {title}\n") == title[:60] != DEFAULT_RUN_NAME


def test_a_long_spec_file_name_names_the_run() -> None:
    stem = "-".join(["migrate", "billing", "tables"] * 6)
    assert auto_name("plain body", f"/specs/{stem}.md").lower() == stem[:60]


def test_a_key_inside_a_long_run_leaves_no_part_of_it_in_the_name() -> None:
    key = github_classic()
    name = auto_name(f"# deploy-notes-{key}-" + "x" * 80 + "\n")
    assert name != DEFAULT_RUN_NAME
    assert all(key[i : i + 8] not in name for i in range(len(key) - 7))
