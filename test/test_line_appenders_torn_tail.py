"""Channel history and the notification log after a torn last line or a failed append.

Both stores append one JSON record per line, and their readers skip a line they
cannot parse. A kill between a partial write and its newline leaves a torn last
line; a full disk keeps the bytes a failed write accepted. Either way the next
record must start on a fresh line, and a failed append must leave the file as it
was, or the reader drops the old row and the new one together.

The failed-write test runs the append in a child process whose file-size limit
(``RLIMIT_FSIZE``) ends partway through the new line, so the kernel takes the
first part and the next write fails, the short write a full disk makes. The
parent then appends with no limit, as when space comes back, and reads the file
back with the store's own reader. All state is under ``tmp_path``, and the child
gets ``KIROCREW_HOME`` pointed there too.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import kiro_crew
from kiro_crew.channel_history import ChannelHistory, HistoryEntry
from kiro_crew.dashboard.state_parts import notification_log
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

STAMP = "2026-12-22T03:00:00+00:00"
KINDS = ("channel", "notification")

_CHILD = textwrap.dedent("""
    import json, resource, signal, sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from test_line_appenders_torn_tail import append_one
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    home, hard = Path(sys.argv[2]), resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    raised = {}
    for kind, limit in json.loads(sys.argv[3]).items():
        # Soft limit only, per store, so the next store can raise it again.
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
        try:
            append_one(kind, home, "PARTIAL", "x" * 400)
        except OSError as exc:
            raised[kind] = exc.errno
        else:
            raised[kind] = None
    print(json.dumps(raised))
    """)

# Linux only: macOS checks RLIMIT_FSIZE against the descriptor offset, not the
# append position, so the limit there does not make the short write a full disk makes.
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_FSIZE models a full disk on Linux"
)


def store_path(kind: str, home: Path) -> Path:
    """The file each store appends to, under the data home *home*."""
    if kind == "channel":
        return home / "history" / "C1.jsonl"
    return home / "notifications.jsonl"


def append_one(kind: str, home: Path, tag: str, pad: str = "") -> None:
    """Append one record tagged *tag* through the store's own appender."""
    if kind == "channel":
        history = ChannelHistory(history_dir=home / "history")
        history._append_to_disk("C1", HistoryEntry("u", tag + pad, wall_ts=time.time()))
    else:
        notification_log._persist_notification({"id": tag, "ts": STAMP, "title": tag + pad})


def read_back(kind: str, home: Path) -> list[str]:
    """The tags the store's reader returns, in file order."""
    if kind == "channel":
        history = ChannelHistory(history_dir=home / "history")
        history.set_observe("C1")
        return [e.text for e in history._channels.get("C1", [])]
    return [str(n.get("id")) for n in notification_log._load_notifications()]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    monkeypatch.setattr(notification_log, "_seen_file", None)
    return tmp_path


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "tail",
    [b'{"user": "u", "text": "to', b"\x00" * 40, b'{"user": "u"}\r'],
    ids=["torn", "nul", "bare-cr"],
)
def test_the_next_record_after_a_torn_tail_reads_back_whole(home, kind, tail):
    append_one(kind, home, "first")
    with open(store_path(kind, home), "ab") as handle:
        handle.write(tail)  # a kill mid-append: no handler ran
    append_one(kind, home, "NEW")
    rows = read_back(kind, home)
    assert rows[0] == "first" and rows[-1] == "NEW", rows


@pytest.mark.parametrize("kind", KINDS)
def test_an_append_writes_what_a_text_mode_append_writes(home, kind):
    """Control: on a healthy file, missing at first, the bytes are the old ones."""
    append_one(kind, home, "first")
    append_one(kind, home, "caf\u00e9 \u2713")
    raw = store_path(kind, home).read_bytes()
    lines = raw.decode("utf-8").split(os.linesep)
    assert lines[-1] == "" and len(lines) == 3, raw
    with open(home / "expected.jsonl", "w", encoding="utf-8") as handle:
        for line in lines[:-1]:
            handle.write(line + "\n")
    assert (home / "expected.jsonl").read_bytes() == raw
    assert read_back(kind, home) == ["first", "caf\u00e9 \u2713"]


@pytest.mark.parametrize("kind", KINDS)
def test_a_record_after_a_crlf_ended_line_starts_no_blank_line(home, kind):
    append_one(kind, home, "first")
    path = store_path(kind, home)
    path.write_bytes(path.read_bytes().rstrip(b"\r\n") + b"\r\n")
    append_one(kind, home, "NEW")
    assert path.read_bytes().count(b"\n") == 2, "a CRLF end needs no extra line break"
    assert read_back(kind, home) == ["first", "NEW"]


@linux_only
def test_a_failed_append_leaves_the_file_as_it_was(home):
    """One child for both stores, so the module pays for one interpreter start."""
    before, limits = {}, {}
    for kind in KINDS:
        append_one(kind, home, "first")
        before[kind] = store_path(kind, home).read_bytes()
        limits[kind] = len(before[kind]) + 40
    # The child imports the same kiro_crew this test does, not whatever the venv installed.
    src = str(Path(kiro_crew.__file__).resolve().parents[1])
    env = {**os.environ, "KIROCREW_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [src, os.environ.get("PYTHONPATH")]))
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, str(Path(__file__).parent), str(home), json.dumps(limits)],
        cwd=str(home),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=FALLBACK_TIMEOUT_SECS,  # under the test's own timeout, so a stalled child is named
    )
    assert done.returncode == 0, done.stderr[-2000:]
    raised = json.loads(done.stdout.strip().splitlines()[-1])
    assert raised == {kind: None for kind in KINDS}, "both stores log a failed append and go on"
    for kind in KINDS:
        assert store_path(kind, home).read_bytes() == before[kind], f"{kind}: partial row left"
        append_one(kind, home, "NEW")
        assert read_back(kind, home) == ["first", "NEW"], kind
