"""A damaged session_index.db is removed and rebuilt, with one warning.

The index is derived data: every row is a copy of a transcript still on disk, so
a file SQLite calls damaged is removed and a new, empty index opens in its place
for the next backfill to refill. A file that will not go, or an open that fails
for any other reason, leaves the index off and logs one warning. Only the index
and its own sidecars may go; the transcripts beside them never do.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from kiro_crew import history_index, history_search
from kiro_crew._sqlite_compat import fts5_available, sqlite3
from kiro_crew.history import ConversationLog
from kiro_crew.history_index import INDEX_FILENAME, SessionSearchIndex
from kiro_crew.history_search import parse_search_query
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

pytestmark = pytest.mark.skipif(not fts5_available(), reason="SQLite built without FTS5")

_GARBAGE = b"this is not a database " * 400


def _truncated_index(tmp_path: Path) -> bytes:
    """A valid index cut to 100 bytes: SQLite reads it as malformed."""
    good = tmp_path / "good" / INDEX_FILENAME
    SessionSearchIndex(good).close()
    return good.read_bytes()[:100]


def _warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == history_index.__name__ and r.levelno == logging.WARNING
    ]


def _hits(index: SessionSearchIndex, query: str) -> set[str]:
    needles, _phrase, _floor = parse_search_query(query)
    _fresh, per_needle = index.shortlist({}, needles)
    assert per_needle is not None
    return set().union(*per_needle.values())


def _sync(index: SessionSearchIndex, folder: Path, key: str, text: str) -> None:
    path = folder / f"{key}.jsonl"
    path.write_text(text, encoding="utf-8")
    st = path.stat()
    index.sync(
        key, mtime_ns=st.st_mtime_ns, size=st.st_size, dev=st.st_dev, ino=st.st_ino, texts=[text]
    )


@pytest.mark.parametrize("shape", ["garbage", "truncated"])
def test_damaged_index_is_removed_and_reopened_empty(tmp_path, opened, caplog, shape):
    data = _GARBAGE if shape == "garbage" else _truncated_index(tmp_path)
    folder = tmp_path / "sessions"
    db = folder / ".index" / INDEX_FILENAME
    db.parent.mkdir(parents=True)
    db.write_bytes(data)
    transcript = folder / "chat-a.jsonl"
    transcript.write_text('{"role": "user", "content": "keep me"}\n', encoding="utf-8")
    caplog.set_level(logging.WARNING, logger=history_index.__name__)

    index = opened(SessionSearchIndex(db))

    assert index.available
    # A working index again: a row written now is found by the shortlist.
    _sync(index, folder, "chat-b", "quarterly report draft")
    assert "chat-b" in _hits(index, "quarterly")
    # Removed, not kept as a copy: it holds message text a later delete could not scrub.
    assert sorted(p.name for p in db.parent.iterdir() if "corrupt" in p.name) == []
    assert transcript.read_text(encoding="utf-8") == '{"role": "user", "content": "keep me"}\n'
    messages = _warnings(caplog)
    assert len(messages) == 1
    assert str(db) in messages[0] and "removed it and started an empty index" in messages[0]


def test_damaged_index_the_backfill_refills(tmp_path, monkeypatch, caplog):
    """The projection's own instance comes back on, and one backfill fills it."""
    monkeypatch.setattr(history_search, "_INDEX_QUIET_WINDOW_SECS", 0.0)
    log = ConversationLog(base_dir=tmp_path)
    log.append("chat-a", "user", "the quarterly report draft is in review")
    db = tmp_path / ".index" / INDEX_FILENAME
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(_GARBAGE)
    caplog.set_level(logging.WARNING, logger=history_index.__name__)
    projection = log._catalog_projection
    try:
        assert projection.search_index.available
        report = projection.backfill_index(budget_secs=FALLBACK_TIMEOUT_SECS)
        assert report["indexed"] == 1
    finally:
        projection.search_index.close()
    assert (tmp_path / "chat-a.jsonl").exists()
    assert len(_warnings(caplog)) == 1


def test_damaged_index_that_will_not_go_stays_off_and_says_so(
    tmp_path, opened, monkeypatch, caplog
):
    """Another program holding the file (Windows) keeps today's behaviour, with a warning."""
    db = tmp_path / INDEX_FILENAME
    db.write_bytes(_GARBAGE)
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        if self == db:
            raise PermissionError(32, "The process cannot access the file", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    caplog.set_level(logging.WARNING, logger=history_index.__name__)

    index = opened(SessionSearchIndex(db))

    assert not index.available
    assert db.read_bytes() == _GARBAGE
    messages = _warnings(caplog)
    assert len(messages) == 1 and "kept in place" in messages[0] and str(db) in messages[0]


def test_an_index_that_is_not_damaged_is_never_removed(tmp_path, opened, monkeypatch, caplog):
    """A lock or a full disk is not damage: the file stays, the index stays off, one warning."""
    db = tmp_path / INDEX_FILENAME
    SessionSearchIndex(db).close()
    before = db.read_bytes()

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(history_index, "enable_wal", locked)
    caplog.set_level(logging.WARNING, logger=history_index.__name__)

    index = opened(SessionSearchIndex(db))

    assert not index.available
    assert db.read_bytes() == before
    messages = _warnings(caplog)
    assert len(messages) == 1 and "could not be opened" in messages[0]


def test_an_index_another_process_just_rebuilt_is_kept(tmp_path, opened, monkeypatch, caplog):
    """A damage error followed by a good re-open means someone else replaced the file."""
    db = tmp_path / INDEX_FILENAME
    first = opened(SessionSearchIndex(db))
    _sync(first, tmp_path, "chat-a", "quarterly report draft")
    first.close()
    real = SessionSearchIndex._ensure_open
    calls = {"n": 0}

    def damaged_once(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.DatabaseError("file is not a database")
        return real(self)

    monkeypatch.setattr(SessionSearchIndex, "_ensure_open", damaged_once)
    caplog.set_level(logging.WARNING, logger=history_index.__name__)

    index = opened(SessionSearchIndex(db))

    assert index.available
    assert "chat-a" in _hits(index, "quarterly")
    assert _warnings(caplog) == []
