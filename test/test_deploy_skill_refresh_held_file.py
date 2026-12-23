"""The deploy-skill refresh on Windows, where another process can hold a file in the copy.

Windows refuses to delete an open file, and to rename a folder with an open file in it.
The refresh runs at every gateway start, so a hold must neither end the start nor cost
the copy its managed marker: an unmarked copy reads as user-placed and is never refreshed.

On Windows the hold is a real handle. Elsewhere ``_Hold`` makes ``os.rename`` and
``os.unlink`` refuse as Windows does, and every test reads ``IS_WINDOWS`` as there.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from kiro_crew import atomic_write, deploy, platform_compat
from kiro_crew.skills_discovery import _iter_skill_files


def _spy_on_renames(
    monkeypatch: pytest.MonkeyPatch, skills: Path, spy: Callable[[Path, Path], None]
) -> None:
    """Send renames of entries in *skills* to *spy*. Every other rename in the process is real."""
    rename = os.rename

    def _rename(src, dst, **kwargs):  # type: ignore[no-untyped-def]
        if Path(os.fsdecode(src)).parent == skills:
            spy(Path(src), Path(dst))
        else:
            rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", _rename)


class _Hold:
    """An open handle on *path*, closed by itself after *refusals* refused renames."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, path: Path, refusals: int | None = None
    ) -> None:
        self._handle = open(path, "rb")
        self.refused = 0
        rename, unlink = os.rename, os.unlink

        def _rename(src: Path, dst: Path) -> None:
            try:
                if os.name != "nt" and not self._handle.closed and src in path.parents:
                    raise PermissionError(errno.EACCES, "simulated [WinError 5]", str(src))
                rename(src, dst)
            except PermissionError:
                self.refused += 1
                if self.refused == refusals:
                    self.close()
                raise

        def _unlink(name, **kwargs):  # type: ignore[no-untyped-def]
            # rmtree passes a bare name and a folder descriptor.
            if not self._handle.closed and os.path.samestat(
                os.stat(name, **kwargs), os.fstat(self._handle.fileno())
            ):
                raise PermissionError(errno.EACCES, "simulated [WinError 32]", str(name))
            unlink(name, **kwargs)

        skills = next(folder for folder in path.parents if folder.name == "skills")
        _spy_on_renames(monkeypatch, skills, _rename)
        if os.name != "nt":
            monkeypatch.setattr(os, "unlink", _unlink)

    def close(self) -> None:
        self._handle.close()


@pytest.fixture()
def copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An installed copy one release behind the package."""
    packaged = tmp_path / "packaged" / "artifact-deploy"
    (packaged / "scripts").mkdir(parents=True)
    for name in ("SKILL.md", "scripts/deploy.sh", "scripts/gone.sh"):
        (packaged / name).write_text("old", encoding="utf-8")
    home = tmp_path / "home"
    monkeypatch.setattr(deploy, "config_dir", lambda: home)
    monkeypatch.setattr(deploy, "_SKILLS_DIR", packaged.parent)
    monkeypatch.setattr(atomic_write, "_REPLACE_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    deploy._register_core_skills()
    (packaged / "SKILL.md").write_text("new", encoding="utf-8")
    (packaged / "scripts" / "deploy.sh").write_text("new", encoding="utf-8")
    (packaged / "scripts" / "gone.sh").unlink()
    return home / "skills" / "artifact-deploy"


OLD = {
    deploy._MANAGED_MARKER: "",
    "SKILL.md": "old",
    "scripts/deploy.sh": "old",
    "scripts/gone.sh": "old",
}
NEW = {deploy._MANAGED_MARKER: "", "SKILL.md": "new", "scripts/deploy.sh": "new"}


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in root.rglob("*")
        if path.is_file()
    }


def _assert_only(copy: Path, tree: dict[str, str]) -> None:
    """*copy* holds *tree*, and nothing else is left in ``skills`` or beside it."""
    assert _tree(copy) == tree
    assert os.listdir(copy.parent) == [copy.name]
    assert os.listdir(copy.parent.parent) == ["skills"]


def _fill_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def _full(_src, dst, **_kwargs):  # type: ignore[no-untyped-def]
        Path(dst).mkdir(exist_ok=True)
        (Path(dst) / "SKILL.md").write_text("pa", encoding="utf-8")
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(deploy, "shutil", SimpleNamespace(copytree=_full))


@pytest.mark.parametrize("name", ["SKILL.md", "scripts/deploy.sh", deploy._MANAGED_MARKER])
def test_a_long_hold_keeps_the_whole_copy_and_a_later_start_refreshes_it(
    copy: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    hold = _Hold(monkeypatch, copy / name)
    try:
        with caplog.at_level(logging.WARNING, logger=deploy.logger.name):
            deploy._register_core_skills()  # must not raise: the gateway start awaits it
        assert hold.refused == atomic_write._REPLACE_MAX_ATTEMPTS
        _assert_only(copy, OLD)
        assert "Did not refresh deploy skill artifact-deploy" in caplog.text
    finally:
        hold.close()

    deploy._register_core_skills()

    _assert_only(copy, NEW)


def test_a_restore_reports_a_hold_and_keeps_the_copy(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = _Hold(monkeypatch, copy / "SKILL.md")
    try:
        with pytest.raises(PermissionError):
            deploy._register_core_skills(only=copy.name)
        _assert_only(copy, OLD)
    finally:
        hold.close()


def test_a_brief_hold_only_delays_the_refresh(copy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hold = _Hold(monkeypatch, copy / "SKILL.md", refusals=2)
    try:
        deploy._register_core_skills()
    finally:
        hold.close()

    assert hold.refused == 2
    _assert_only(copy, NEW)


def test_a_hold_on_a_copy_with_no_skill_file_ends_the_start(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (copy / "SKILL.md").unlink()
    hold = _Hold(monkeypatch, copy / "scripts" / "deploy.sh")
    try:
        with pytest.raises(PermissionError):
            deploy._register_core_skills()
    finally:
        hold.close()

    _assert_only(copy, {name: text for name, text in OLD.items() if name != "SKILL.md"})


def test_a_name_that_is_taken_is_left_alone(copy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = [copy.with_name(".old-aaaa"), copy.with_name(".new-bbbb")]
    for folder in kept:
        shutil.copytree(copy, folder)
    names = iter(["aaaa", "bbbb", "cccc"])
    monkeypatch.setattr(deploy, "secrets", SimpleNamespace(token_hex=lambda _size: next(names)))

    deploy._register_core_skills()

    assert _tree(copy) == NEW
    assert [_tree(folder) for folder in kept] == [OLD, OLD]
    assert sorted(os.listdir(copy.parent)) == sorted([copy.name, *(f.name for f in kept)])


def test_any_other_rename_error_ends_the_start_and_changes_nothing(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _broken(_src: Path, _dst: Path) -> None:
        raise OSError(errno.EIO, "bad disk")

    _spy_on_renames(monkeypatch, copy.parent, _broken)

    with pytest.raises(OSError, match="bad disk"):
        deploy._register_core_skills()

    _assert_only(copy, OLD)


def test_a_failed_copy_leaves_the_old_one_in_place(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill_disk(monkeypatch)

    with pytest.raises(OSError, match="disk full"):
        deploy._register_core_skills()

    _assert_only(copy, OLD)


def test_a_failed_first_install_leaves_no_folder_and_the_next_start_installs(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.rmtree(copy)
    with monkeypatch.context() as patch:
        _fill_disk(patch)
        with pytest.raises(OSError, match="disk full"):
            deploy._register_core_skills()
    assert os.listdir(copy.parent) == []

    deploy._register_core_skills()

    _assert_only(copy, NEW)


def test_a_partial_first_install_that_cannot_be_removed_keeps_the_first_error(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.rmtree(copy)
    _fill_disk(monkeypatch)
    asked = []
    monkeypatch.setattr(deploy, "rmtree_force", lambda path: bool(asked.append(path)))

    with pytest.raises(OSError, match="disk full"):
        deploy._register_core_skills()

    assert asked == [copy]


def test_a_folder_that_takes_the_name_before_a_first_install_is_kept(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.rmtree(copy)
    mkdir = Path.mkdir

    def _late(path: Path, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        if path == copy:
            mkdir(copy)
            (copy / "SKILL.md").write_text("mine", encoding="utf-8")
        mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _late)

    with pytest.raises(FileExistsError):
        deploy._register_core_skills()

    _assert_only(copy, {"SKILL.md": "mine"})


def _refuse_renames_onto(monkeypatch: pytest.MonkeyPatch, copy: Path, sources: str) -> None:
    rename = os.rename

    def _rename(src: Path, dst: Path) -> None:
        if dst == copy and src.name.startswith(sources):
            raise PermissionError(errno.EACCES, "refused", str(src))
        rename(src, dst)

    _spy_on_renames(monkeypatch, copy.parent, _rename)


def test_a_start_with_no_hold_warns_about_nothing(
    copy: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        deploy._register_core_skills()

    _assert_only(copy, NEW)
    assert [r.getMessage() for r in caplog.records if str(copy.parent) in r.getMessage()] == []


def test_a_new_copy_that_vanished_puts_the_old_one_back(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = os.rename

    def _vanished(src: Path, dst: Path) -> None:
        if src.name.startswith(".new-"):
            shutil.rmtree(src)
        rename(src, dst)

    _spy_on_renames(monkeypatch, copy.parent, _vanished)

    with pytest.raises(FileNotFoundError):
        deploy._register_core_skills()

    _assert_only(copy, OLD)


def test_a_new_copy_that_cannot_take_the_name_leaves_the_old_one_in_use(
    copy: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _refuse_renames_onto(monkeypatch, copy, ".new-")

    with caplog.at_level(logging.WARNING, logger=deploy.logger.name):
        deploy._register_core_skills()

    _assert_only(copy, OLD)
    assert "Did not refresh deploy skill artifact-deploy" in caplog.text


def test_an_old_copy_that_cannot_go_back_is_kept_and_named(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_renames_onto(monkeypatch, copy, ".")

    with pytest.raises(OSError, match="could not move") as caught:
        deploy._register_core_skills()

    (aside,) = copy.parent.iterdir()
    assert str(aside) in str(caught.value)
    assert _tree(aside) == OLD


def _put_users_folder_at(copy: Path) -> None:
    copy.mkdir()
    (copy / "SKILL.md").write_text("mine", encoding="utf-8")


def test_a_folder_that_replaces_ours_during_a_failed_first_install_is_kept(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.rmtree(copy)

    def _replaced(_src, dst, **_kwargs):  # type: ignore[no-untyped-def]
        if dst.exists():
            shutil.move(dst, tmp_path / "ours")
        _put_users_folder_at(dst)
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(deploy, "shutil", SimpleNamespace(copytree=_replaced))

    with pytest.raises(OSError, match="disk full"):
        deploy._register_core_skills()

    assert _tree(copy) == {"SKILL.md": "mine"}


@pytest.mark.parametrize("only", [None, "artifact-deploy"])
def test_a_marker_that_cannot_be_looked_up_is_an_error_and_the_copy_goes_back(
    copy: Path, monkeypatch: pytest.MonkeyPatch, only: str | None
) -> None:
    """A restore must not report success, nor a start call the managed copy user-placed."""
    stat = os.stat

    def _broken(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(path).endswith(deploy._MANAGED_MARKER) and ".old-" in str(path):
            raise OSError(errno.EIO, "bad disk")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", _broken)
        with pytest.raises(OSError, match="bad disk"):
            deploy._register_core_skills(only=only)

    _assert_only(copy, OLD)


def test_a_users_folder_swapped_in_during_the_retry_is_put_back(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rename = os.rename
    calls = []

    def _swapped(src: Path, dst: Path) -> None:
        calls.append(src)
        if len(calls) == 1:
            rename(copy, tmp_path / "managed")
            _put_users_folder_at(copy)
            raise PermissionError(errno.EACCES, "refused", str(src))
        rename(src, dst)

    _spy_on_renames(monkeypatch, copy.parent, _swapped)

    with caplog.at_level(logging.WARNING, logger=deploy.logger.name):
        deploy._register_core_skills()

    _assert_only(copy, {"SKILL.md": "mine"})
    assert "Skipping deploy skill artifact-deploy: user-placed" in caplog.text


def test_a_folder_that_takes_the_name_between_the_renames_is_not_removed(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rename = os.rename

    def _late(src: Path, dst: Path) -> None:
        rename(src, dst)
        if src == copy:
            _put_users_folder_at(copy)

    _spy_on_renames(monkeypatch, copy.parent, _late)

    with pytest.raises(OSError, match="could not move"):
        deploy._register_core_skills()

    assert _tree(copy) == {"SKILL.md": "mine"}
    (aside,) = copy.parent.glob(".*")
    assert _tree(aside) == OLD


def test_a_kill_at_any_step_leaves_a_folder_the_next_start_refreshes(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill leaves what is on disk at that moment, so each step's state is kept and reused.

    The next start may fail too, on a full disk; the one after must recover.
    """
    copytree = shutil.copytree
    stops: list[Path] = []
    recording = True

    def _stop_here() -> None:
        nonlocal recording
        if recording:
            recording = False  # this copy goes through the wrapped function too
            stops.append(tmp_path / f"stop-{len(stops)}")
            copytree(copy.parent.parent, stops[-1])
            recording = True

    def _stop_before(owner, name: str) -> None:  # type: ignore[no-untyped-def]
        step = getattr(owner, name)

        def _wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
            if any(copy.parent in Path(os.fsdecode(arg)).parents for arg in args[:2]):
                _stop_here()
            return step(*args, **kwargs)

        monkeypatch.setattr(owner, name, _wrapped)

    _stop_before(shutil, "copytree")  # also before the subfolder, so part way
    _stop_before(deploy, "ensure_owner_rwx_dirs")
    _stop_before(os, "rename")
    _stop_before(deploy, "rmtree_force")
    deploy._register_core_skills()
    recording = False

    _assert_only(copy, NEW)
    for home in stops:
        live = home / "skills" / copy.name
        monkeypatch.setattr(deploy, "config_dir", lambda home=home: home)
        assert not live.exists() or _tree(live) in (OLD, NEW)
        was_there = live.exists()
        with monkeypatch.context() as patch:
            _fill_disk(patch)
            with pytest.raises(OSError, match="disk full"):
                deploy._register_core_skills()
        assert live.exists() == was_there
        assert not was_there or _tree(live) in (OLD, NEW)
        deploy._register_core_skills()
        assert _tree(live) == NEW
    # Two for the copy, one for its modes, two renames and a removal.
    assert len(stops) >= 6


def test_an_old_copy_that_cannot_be_removed_does_not_end_the_start(
    copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy, "rmtree_force", lambda _path: False)

    deploy._register_core_skills()

    assert _tree(copy) == NEW
    (aside,) = copy.parent.glob(".old-*")
    assert _tree(aside) == OLD
    assert [name for name, _ in _iter_skill_files(copy.parent)] == [copy.name]
    packaged = Path(deploy.__file__).with_name("skills")
    assert len(aside.name) <= min(len(skill.name) for skill in packaged.iterdir())


def test_a_linked_skills_folder_is_refreshed_inside_that_folder(
    copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder that holds the real ``skills`` may be one this account cannot change."""
    volume = tmp_path / "volume"
    volume.mkdir()
    real = volume / "skills"
    shutil.move(copy.parent, real)
    platform_compat.symlink_or_junction(str(real), str(copy.parent))
    moved_to = []
    rename, mkdir = os.rename, os.mkdir

    def _record(src: Path, dst: Path) -> None:
        moved_to.append(dst.parent.resolve())
        rename(src, dst)

    def _denied_beside(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path).parent.resolve() == volume.resolve() and not os.path.lexists(path):
            raise PermissionError(errno.EACCES, "denied", str(path))
        mkdir(path, *args, **kwargs)

    _spy_on_renames(monkeypatch, copy.parent, _record)
    monkeypatch.setattr(os, "mkdir", _denied_beside)

    deploy._register_core_skills()

    assert moved_to == [real.resolve()] * 2
    assert os.listdir(volume) == ["skills"]
    _assert_only(copy, NEW)
