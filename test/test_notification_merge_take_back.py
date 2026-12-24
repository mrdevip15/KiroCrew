"""A notification merge and a failed bell-note append on the same live file.

``_persist_notification`` appends through ``atomic_write.append_line``, which takes a
failed write back by truncating the file to its size before that write. That is safe
only while nothing else appends in between, so the restore merge and the dashboard
import run their merge on the notification worker that runs every persist. Here a
persist reads the size, a merge is started while that persist holds the worker, and
the persist's write then fails part-way: every imported record must still be in the
live file, whole.
"""

from __future__ import annotations

import errno
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
import snapshot_helpers
from snapshot_helpers import unpinnable_argv

import kiro_crew.atomic_write as aw
from conftest import requires_o_nofollow
from kiro_crew import snapshot as snapshot_mod
from kiro_crew.dashboard import state as dashboard_state
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

# Shared with the sibling snapshot modules, bound by assignment so pytest registers it.
_no_gateway = snapshot_helpers._no_gateway

LIVE = {"ts": "2026-02-01T00:00:00+00:00", "title": "live", "kind": "agent"}
ARCHIVE = [
    {"ts": f"2026-03-0{i}T00:00:00+00:00", "title": f"archive-{i}", "kind": "agent"}
    for i in range(1, 4)
]


def _restore(snap: Path, home: Path, monkeypatch) -> Callable[[], None]:
    return lambda: snapshot_mod._do_merge(
        snap, home, ["notifications"], allow_unpinned=bool(unpinnable_argv())
    )


def _import(snap: Path, home: Path, monkeypatch) -> Callable[[], None]:
    """Build the archive first, so the racing thread holds no patch of its own."""
    from kiro_crew.portability import apply_import_zip, create_export_zip

    with patch("kiro_crew.portability.config_dir", return_value=snap):
        with patch.dict(os.environ, {"KIROCREW_HOME": str(snap)}):
            zip_bytes, _ = create_export_zip()
    archive = snap.parent / "export.zip"
    archive.write_bytes(zip_bytes)
    monkeypatch.setattr("kiro_crew.portability.config_dir", lambda: home)
    return lambda: apply_import_zip(archive, mode="merge")


@requires_o_nofollow
@pytest.mark.parametrize("merge", [_restore, _import], ids=["restore", "import"])
def test_a_failed_note_append_keeps_every_record_a_concurrent_merge_imported(
    tmp_path, monkeypatch, merge
):
    snap, home = tmp_path / "snap", tmp_path / "home"
    snap.mkdir()
    home.mkdir()
    (snap / "notifications.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in ARCHIVE), encoding="utf-8"
    )
    live = home / "notifications.jsonl"
    live.write_text(json.dumps(LIVE) + "\n", encoding="utf-8")
    run = merge(snap, home, monkeypatch)
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setattr(dashboard_state, "_notification_io_pool", None)

    pool = dashboard_state._notification_io_executor()
    merge_waits_or_ended = threading.Event()
    merge_errors: list[BaseException] = []
    real_submit = pool.submit

    def submit(fn, *args, **kwargs):
        if threading.current_thread().name == "merge":
            merge_waits_or_ended.set()  # the merge queued behind the persist
        return real_submit(fn, *args, **kwargs)

    monkeypatch.setattr(pool, "submit", submit)

    def run_merge() -> None:
        try:
            run()
        except BaseException as exc:  # noqa: BLE001 -- reported by the assertion below
            merge_errors.append(exc)
        finally:
            merge_waits_or_ended.set()

    merger = threading.Thread(target=run_merge, name="merge")

    real_write_all = aw._write_all
    partial: list[int] = []
    timely: list[bool] = []

    def full_disk(fd, data, path):
        if Path(path) != live or partial:
            return real_write_all(fd, data, path)  # only the bell note's append fails
        # The persist has read the file's size; the merge starts now and either
        # queues behind this persist or appends its rows before this write fails.
        merger.start()
        timely.append(merge_waits_or_ended.wait(FALLBACK_TIMEOUT_SECS))
        partial.append(os.write(fd, data[: len(data) // 2]))
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(aw, "_write_all", full_disk)
    note = {"ts": "2026-04-01T00:00:00+00:00", "title": "bell", "kind": "agent"}
    try:
        persisted = pool.submit(dashboard_state._persist_notification, note).result(
            FALLBACK_TIMEOUT_SECS
        )
    finally:
        if merger.ident is not None:
            merger.join(FALLBACK_TIMEOUT_SECS)
    assert not merger.is_alive() and not merge_errors, merge_errors
    assert persisted is False
    assert timely == [True], "the merge neither ran nor queued while the persist held the file"
    assert partial and partial[0] > 0, "the failed append wrote no partial row to take back"

    rows = [json.loads(line) for line in live.read_text(encoding="utf-8").splitlines()]
    assert [r["title"] for r in rows] == ["live"] + [r["title"] for r in ARCHIVE]
