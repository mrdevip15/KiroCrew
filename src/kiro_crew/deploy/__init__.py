"""KiroCrew core deploy module — AWS deploy engine, profiles, and route handlers.

Core owns the AWS deploy layer directly; the "Artifact Deploy" page lives
at ``/artifacts/deploy`` in the main dashboard.
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
from pathlib import Path

from kiro_crew import platform_compat
from kiro_crew.config.paths import config_dir
from kiro_crew.platform_compat import (
    ensure_owner_rwx_dirs,
    is_link_or_junction,
    rmtree_force,
    unlink_link_or_junction,
)

logger = logging.getLogger(__name__)

_SKILLS_DIR = Path(__file__).resolve().parent / "skills"


_MANAGED_MARKER = ".kirocrew-managed"


def _publish_copy(packaged: Path, copy: Path, *, keep_old: bool) -> None:
    """Replace the managed copy at *copy* with *packaged*, by folder renames.

    *keep_old* lets a refused refresh go on with the old copy, for a gateway start; a
    restore the user asked for raises instead.

    Windows only. It refuses to rename a folder while a file inside is held open, and a
    refused rename changes nothing. A stop at any point leaves the old copy, the new one
    or nothing at *copy*, never a partial folder.
    """
    # Lazy for the same import budget as ``read_uninstalled`` below.
    from kiro_crew.atomic_write import rename_with_retry

    # Siblings share the volume and permissions of *copy*, also when ``skills`` is a link.
    # Skill discovery skips dot folders. No packaged skill has a shorter name than these.
    while True:
        token = secrets.token_hex(2)
        new, old = copy.with_name(f".new-{token}"), copy.with_name(f".old-{token}")
        if not (os.path.lexists(new) or os.path.lexists(old)):
            break
    new.mkdir()  # refuses a taken name, so only our own folder is removed below
    published = False
    try:
        shutil.copytree(packaged, new, dirs_exist_ok=True)
        ensure_owner_rwx_dirs(new)
        (new / _MANAGED_MARKER).write_text("")
        try:
            rename_with_retry(copy, old)
            try:
                # Read where it moved to: another folder can take the name during the retry.
                # ``exists()`` can read a failed lookup as "not ours"; any other error raises.
                try:
                    os.stat(old / _MANAGED_MARKER)
                    ours = True
                except FileNotFoundError:
                    ours = False
                if ours:
                    rename_with_retry(new, copy)
                    published = True
            finally:
                if not published:
                    try:
                        rename_with_retry(old, copy)
                    except OSError as exc:
                        raise OSError(f"could not move {old} back to {copy}: {exc}") from exc
        except PermissionError as exc:
            if not (keep_old and (copy / "SKILL.md").is_file()):
                raise
            logger.warning(
                "Did not refresh deploy skill %s; the installed copy at %s stays in use. "
                "Windows refused to move a folder: a program holds a file in it open, or "
                "this account may not change it. Each start tries again (%s)",
                copy.name,
                copy,
                exc,
            )
        else:
            if not ours:
                logger.warning("Skipping deploy skill %s: user-placed at %s", copy.name, copy)
            else:
                rmtree_force(old)  # logs what it cannot remove
    finally:
        if not published and os.path.lexists(new):
            rmtree_force(new)


def _register_core_skills(only: str | None = None) -> None:
    """Idempotently install deploy skills into <home>/skills/.

    ``only`` limits the pass to that one skill, so restoring one deleted skill
    does not replace every other managed copy under a live gateway.

    Always copies (never symlinks) so that _find_skills' realpath containment
    check sees the skill files as living inside the skill root. A symlink whose
    target is in site-packages resolves outside the root and gets pruned.

    Called at gateway startup. Uses config_dir() so pods/tests isolate correctly.

    Safety: only removes/replaces directories that contain a `.kirocrew-managed`
    marker file (written by us on creation). User-placed directories with the
    same name are left untouched with a warning.
    """
    target = config_dir() / "skills"
    target.mkdir(parents=True, exist_ok=True)
    # Imported here, not at the top: ``kiro_crew.deploy`` loads on mcp-core's tool-list
    # path, which test_mcp_listing_import_budget holds to a module ceiling.
    from kiro_crew.skills_uninstalled import read_uninstalled

    # Same contract as the builtin sync: a deploy skill the user deleted from
    # the dashboard is not reinstalled behind their back.
    uninstalled = read_uninstalled(target)

    for skill_dir in _SKILLS_DIR.iterdir():
        if not skill_dir.is_dir():
            continue
        if only is not None and skill_dir.name != only:
            continue
        if skill_dir.name in uninstalled:
            continue
        link = target / skill_dir.name
        installed = False

        # Migration: if an existing entry is a LINK (from older versions, or
        # an app whose skill shares this name -- apps/bridges_skills.py publishes
        # ``<home>/skills/<skill>`` through ``symlink_or_junction``, which is
        # a directory JUNCTION on unelevated Windows), detach it and replace
        # it with a fresh copy regardless of target match. Link-first, and
        # through the junction-aware pair: ``is_symlink()`` answers False for
        # a junction, so a live one reached the ``exists()`` branch below and
        # ``rmtree_force`` refused it (stdlib rmtree will not descend a
        # junction root), aborting gateway startup; a dangling one answers
        # False to ``exists()`` too, fell through every branch, and the
        # copytree crashed on the surviving entry with FileExistsError.
        # ``unlink_link_or_junction`` removes the LINK, never its target.
        if is_link_or_junction(link):
            unlink_link_or_junction(link)
        elif link.exists():
            # Real directory exists at that name — only remove if we created it
            if not (link / _MANAGED_MARKER).exists():
                logger.warning(
                    "Skipping deploy skill %s: user-placed directory at %s "
                    "(remove it manually to allow KiroCrew to manage this skill)",
                    skill_dir.name,
                    link,
                )
                continue
            installed = True
            # A managed copy made from a read-only source carries read-only
            # FILES (copytree preserves file modes), which plain rmtree
            # refuses on Windows -- and this runs at startup, so that refusal
            # aborts the gateway. rmtree_force clears the read-only bit and
            # retries; a tree that still survives is a genuinely failed
            # install and keeps the fail-loud contract below.
            # On Windows a held file would stop that removal part way, with the
            # marker already gone, so there _publish_copy replaces the copy.
            if not platform_compat.IS_WINDOWS and not rmtree_force(link):
                raise OSError(f"could not remove managed deploy-skill copy {link}")

        # Always copy (not symlink) so realpath stays within skill root.
        made = None
        try:
            if platform_compat.IS_WINDOWS:
                if installed:
                    _publish_copy(skill_dir, link, keep_old=only is None)
                    continue
                link.mkdir()  # refuses a taken name, so only our own folder is removed below
                made = link.stat()
            shutil.copytree(skill_dir, link, dirs_exist_ok=made is not None)
            # copytree preserves source modes verbatim, so a read-only
            # install source (0o555 -- a Nix store path, a read-only mount)
            # yields a copy whose directories reject the marker write below,
            # which the OSError re-raise turns into a gateway abort. Add
            # owner rwx to the copy's directories first: marker creation
            # needs a writable and searchable parent.
            ensure_owner_rwx_dirs(link)
            # Write the managed marker so future refreshes know it's ours
            (link / _MANAGED_MARKER).write_text("")
            logger.debug("Copied deploy skill %s", skill_dir.name)
        except OSError:
            logger.error("Failed to install deploy skill %s", skill_dir.name)
            # A partial copy has no marker, so later starts would skip it as user-placed.
            # Only our own folder goes: another one can have taken its place meanwhile.
            if made and link.exists() and os.path.samestat(made, link.stat()):
                rmtree_force(link)  # logs what it cannot remove
            raise
