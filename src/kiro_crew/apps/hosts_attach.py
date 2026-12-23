"""Attach a machine the owner already has for an app, check it, and detach it.

The owner's routes (``dashboard/handlers_hosts_attach.py``) are the only callers that
create an attached host; ``ctx.hosts.remove`` and the owner's detach remove one. The record
is a ``LaunchJob`` on the attach lane (``cloud/attach_engine.py``): ``launched_by`` is the
app it was attached for, ``profile`` the destination, and ``attach`` the port, the remote
user, the owner's acknowledgement, the app whose page asked, and the last preflight.

Detaching never deletes, stops or changes the machine. It first marks the record as
being removed, which closes pod admission, then closes every forward, waits for the ups admitted before the mark to end, runs
``down`` for each pod this product started there (read again after the downs, so a pod
admitted before the mark is stopped too), ends the shared ssh connection and marks the record removed,
keeping the names of the pods it could not stop. It leaves ``~/kirocrew-host-pods`` on
the host (the job, the shared clone and any pod folder a failed ``down`` left) unless the
owner also asks to clean, which deletes that folder only after every ``down`` succeeded
and no other attachment shares the SSH account, and never through a symlink.
"""

from __future__ import annotations

import asyncio
import builtins
import re
import time
from typing import Any, Optional

from kiro_crew.cloud import attach_engine as ae
from kiro_crew.constants import (
    MIN_NODE_VERSION,
    format_node_version,
    node_version_meets_floor,
    parse_node_version,
)

#: Refused: the app already has ``app_hosts.max_attached_per_app`` attached hosts.
ATTACH_LIMIT_REACHED = "attach_limit_reached"
#: Refused: this app already has that destination and port, or its SSH account, attached.
ALREADY_ATTACHED = "already_attached"
#: Refused: another app has that destination and port, or the SSH account it resolves
#: to, attached now.
ATTACHED_FOR_ANOTHER_APP = "attached_for_another_app"
#: The longest an attached host's ``down`` of one pod may take.
DOWN_WAIT_SECS = 300
#: The longest a detach waits for an up admitted before it to end (three starts and a send).
UP_DRAIN_SECS = 600
#: How often a detach looks whether those ups have ended.
_UP_POLL_SECS = 0.2
#: The pods folder an attached host keeps until the owner cleans it.
PODS_FOLDER = "~/kirocrew-host-pods"


class AttachRefused(Exception):
    """An attach the limits or the records refuse; nothing was created."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _hc() -> Any:
    from kiro_crew.dashboard import handlers_cloud

    return handlers_cloud


def default_label(destination: str, user: str, port: int) -> str:
    """The label an attached host gets when the owner gave none: ``user@host[:port]``.

    *user* is the remote user ``ssh -G`` resolved, else the destination's own.
    """
    named, _sep, host = destination.rpartition("@")
    from kiro_crew.apps.hosts_sdk import MAX_LABEL_CHARS

    who = user or named
    label = (f"{who}@{host}" if who else host) + (f":{port}" if port else "")
    return label[:MAX_LABEL_CHARS]


def attached_jobs(jobs: list, app: str = "") -> list:
    """The attached hosts of *jobs* that stand, for *app* when given."""
    return [
        j
        for j in jobs
        if ae.is_attached(j) and not j.removed_at and (not app or j.launched_by == app)
    ]


def address(destination: str, port: int) -> tuple[str, str, int]:
    """The address an attach names, as the owner typed it: ``(user, host, port)``.

    Whitespace is dropped and the host compared without case. Two different aliases of
    one machine are two addresses: their resolution is the owner's ssh configuration.
    """
    user, _, host = destination.strip().rpartition("@")
    return user, host.lower(), int(port or 0)


def _same_address(job: Any, destination: str, port: int) -> bool:
    return address(job.profile or "", ae.attach_port(job)) == address(destination, port)


def _same_account(job: Any, facts: dict, port: int) -> bool:
    """Whether *job* reaches the SSH account *facts* resolved (``ssh -G``): pods there share
    one host pods folder and their names, whatever alias each attach typed."""
    seen = job.attach or {}
    user, host = str(facts.get("user") or ""), str(facts.get("hostname") or "").lower()
    first = seen.get("resolved_port") or ae.attach_port(job)
    second = facts.get("resolved_port") or port
    return (
        bool(user and host)
        and seen.get("user") == user
        and str(seen.get("hostname") or "").lower() == host
        and first == second
    )


async def create(
    state: Any,
    *,
    app: str,
    destination: str,
    port: int,
    label: str,
    facts: dict,
) -> Any:
    """Record *destination* as a host attached for *app*, inside the owner's limit.

    Counted and created under the launch lock, so two attaches cannot both pass the limit.
    *facts* lands in ``LaunchJob.attach`` beside the port and the time. Raises
    :class:`AttachRefused`.
    """
    from kiro_crew.apps.hosts_sdk import (
        _LIMITS_UNREADABLE_TEXT,
        LAUNCH_RECORD_UNREADABLE,
        LIMITS_UNREADABLE,
        _limits,
    )
    from kiro_crew.cloud import launch_job as lj

    hc = _hc()
    store = await hc._astore(state)
    cfg = await asyncio.to_thread(_limits)
    if cfg is None:
        # The owner's limits are not known: attach nothing, as a launch starts nothing.
        raise AttachRefused(LIMITS_UNREADABLE, _LIMITS_UNREADABLE_TEXT)
    async with hc._launch_lock(state):
        jobs, unreadable = await asyncio.to_thread(store.snapshot)
        if unreadable:
            # An unreadable record may be an attachment: the address and limit checks
            # cannot be completed without it.
            raise AttachRefused(LAUNCH_RECORD_UNREADABLE, UNREADABLE_TEXT)
        every = attached_jobs(jobs)
        standing = [j for j in every if j.launched_by == app]
        taken = [
            j for j in every if _same_address(j, destination, port) or _same_account(j, facts, port)
        ]
        if any(j.launched_by == app for j in taken):
            raise AttachRefused(ALREADY_ATTACHED, "this machine is already attached for the app")
        others = sorted({j.launched_by for j in taken})
        if others:
            raise AttachRefused(
                ATTACHED_FOR_ANOTHER_APP,
                f"{destination} is already attached for {', '.join(others)}; detach it there "
                "first",
            )
        if len(standing) >= cfg.max_attached_per_app:
            raise AttachRefused(
                ATTACH_LIMIT_REACHED,
                f"the app has {len(standing)} attached and the owner allows "
                f"{cfg.max_attached_per_app}",
            )

        def _finished(job: Any) -> None:
            # On the record's first write: a restart between two saves would leave an
            # unfinished record that still counts as attached and blocks a retry.
            job.region = ""
            job.status = lj.DONE
            job.attach = {**facts, "port": port, "attached_at": time.time()}

        return await asyncio.to_thread(
            lambda: store.create(
                profile=destination,
                region="",
                size_key="",
                provider_id=ae.ATTACH_PROVISIONER_ID,
                launched_by=app,
                label=label or default_label(destination, str(facts.get("user") or ""), port),
                prepare=_finished,
            )
        )


async def update_facts(state: Any, job_id: str, facts: dict) -> Any:
    """Merge *facts* into a standing attached host's record, under the launch lock."""
    hc = _hc()
    store = await hc._astore(state)
    async with hc._launch_lock(state):
        fresh = await asyncio.to_thread(store.get, job_id)
        if fresh is None or not ae.is_attached(fresh) or fresh.removed_at:
            return fresh
        if "preflight" in facts:
            jobs, _unreadable = await asyncio.to_thread(store.snapshot)
            facts = _claim_folder(facts, fresh, jobs)
        fresh.attach = {**fresh.attach, **facts}
        await asyncio.to_thread(store.save, fresh)
        return fresh


#: Why an attach or a clean waits while a launch record cannot be read.
UNREADABLE_TEXT = (
    "a launch record cannot be read, so another attachment of this account may be among "
    "them; fix or remove that file, then try again."
)

#: The sentence for a host nothing was ever made on.
NOTHING_MADE = "Nothing was made on the host: this product never reached it."


def folder_made(job: Any) -> bool:
    """Whether anything may have made ``~/kirocrew-host-pods`` on *job*'s host.

    A preflight the host job answered wrote it (``folder_made``, kept once set), and so may
    any ``up`` (a pod or a sent commit on the record).
    """
    facts = getattr(job, "attach", None) or {}
    return bool(facts.get("folder_made") or job.app_pods or job.app_pod_tips)


#: Preflight codes that come after the script was sent: the job may have written its files.
_AFTER_DISPATCH = ("transport_timed_out", "no_answer")


def preflight_facts(preflight: dict) -> dict:
    """What a preflight adds to the record: itself, and ``folder_made`` once the job answered
    or may have (an answer lost after the script was sent)."""
    facts: dict = {"preflight": preflight}
    if preflight.get("reached") is True or preflight.get("code") in _AFTER_DISPATCH:
        facts["folder_made"] = True
    return facts


def recover_down() -> str:
    """What the owner runs on the host to stop an attached pod a detach could not stop.

    The host job's own ``down``, which uses the pod's driver and the attach lane's confined
    folders; a bare ``kirocrew pod down`` reaches the machine user's ordinary pods instead.
    The job is the newest ``job-*`` folder the host has, not this gateway's own version:
    a host the detach could not reach may never have received that one.
    """
    job = f'"$(ls -td {PODS_FOLDER}/job-*/ | head -n 1)host_pod_job.py"'
    return f"KCHP_CONFINE=1 KCHP_SUDO=no python3 {job} down"


def _shares_folder(job: Any, other: Any) -> bool:
    """Whether *other* uses *job*'s host pods folder: the same resolved SSH account.

    Compares what ``ssh -G`` resolved (user, host name, port), not the typed aliases. A
    port either record does not know may match.
    """
    if other.id == job.id:
        return False
    mine, theirs = folder_id(job), folder_id(other)
    if mine and theirs:
        # Both preflights read the folder's own id: the one comparison names can't fool.
        return mine == theirs
    first, second = job.attach or {}, other.attach or {}
    port = first.get("resolved_port") or ae.attach_port(job)
    other_port = second.get("resolved_port") or ae.attach_port(other)
    return (
        other.id != job.id
        and first.get("user") == second.get("user")
        and str(first.get("hostname") or "").lower() == str(second.get("hostname") or "").lower()
        and (not port or not other_port or port == other_port)
    )


async def _clean_folder(state: Any, job: Any, transport: Any) -> tuple[bool, str]:
    """``(cleaned, why kept)``: the remote clean, unless another attachment shares it."""
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.cloud import host_pod_transport as tr

    hc = _hc()
    store = await hc._astore(state)
    # Under the launch lock, so no attach can claim this folder between check and clean.
    async with hc._launch_lock(state):
        jobs, unreadable = await asyncio.to_thread(store.snapshot)
        if unreadable:
            return False, f"{PODS_FOLDER} stays on the host: {UNREADABLE_TEXT}"
        if any(_shares_folder(job, other) for other in attached_jobs(jobs)):
            return False, f"{PODS_FOLDER} stays on the host because another attachment uses it."
        try:
            result = await asyncio.to_thread(
                tr.bounded,
                lambda: transport.run(hps.clean_script(folder_id(job)), timeout_secs=120),
                120 + tr.RUN_GRACE_SECS,
                "clean the host pods folder",
            )
            return (tr.parse_result(result.stdout) or {}).get("ok") is True, ""
        except Exception:  # noqa: BLE001 - the detach stands; the answer says not cleaned
            return False, ""


def _in_flight(state: Any, job_id: str) -> set[str]:
    from kiro_crew.apps.host_pods_sdk import _pending_names

    return {name for jid, name in _pending_names(state) if jid == job_id}


async def _up_tick() -> None:
    await asyncio.sleep(_UP_POLL_SECS)


async def _drain_ups(state: Any, job_id: str) -> set[str]:
    """Wait for the ups admitted on *job_id* before its removal mark; the names still running.

    The mark closes admission, so the set only shrinks; a rebuild still in flight would
    start its pod again after this detach's ``down``.
    """
    deadline = time.monotonic() + UP_DRAIN_SECS
    while _in_flight(state, job_id) and time.monotonic() < deadline:
        await _up_tick()
    return _in_flight(state, job_id)


def _left_behind(
    cleaned: bool, left: list[str], made: bool = True, note: str = "", recover: str = ""
) -> str:
    if note and not left:
        return note
    if not made and not left:
        return NOTHING_MADE
    if left:
        names = ", ".join(left)
        return (
            f"Pods {names} could not be stopped and may still run on the host; there, run "
            f"{recover or 'the host job down'} <name> for each. {PODS_FOLDER} stays on the host; "
            f"if it has no job-* folder, no job of this product is left there to stop them."
        )
    if cleaned:
        return "Nothing this product made is left on the host."
    return f"{PODS_FOLDER} stays on the host: the job, its shared clone and the pods' history."


#: Why a detach ran nothing on the host: the destination now reaches another SSH account.
MOVED_TEXT = (
    "{destination} no longer resolves to the SSH account it was attached as, so nothing was "
    "run on any host."
)


def _detach_lock(state: Any, job_id: str) -> Any:
    from kiro_crew.loop_lock import LoopBoundLock

    locks = getattr(state, "app_host_detach_locks", None)
    if locks is None:
        locks = state.app_host_detach_locks = {}
    return locks.setdefault(job_id, LoopBoundLock())


def detaching(state: Any, job_id: str) -> bool:
    """Whether a detach of *job_id* runs now (the lifetime sweep leaves that host to it)."""
    lock = (getattr(state, "app_host_detach_locks", None) or {}).get(job_id)
    return bool(lock is not None and lock.locked())


async def detach(state: Any, job: Any, *, clean: bool = False) -> tuple[Any, dict]:
    """Detach attached host *job*: ``(updated record, {detached, pods_stopped, ...})``.

    Never deletes, stops or changes the machine itself. A host that cannot be reached is
    still forgotten; the answer says what may still run there. One detach of a host runs
    at a time: a second caller (the owner, the app, the sweep) waits for the first and then
    reads the record removed, so no ``down`` or clean runs twice, and gets the first one's
    answer (``pods_left`` and all), kept per host on *state* (``app_host_detach_results``).
    """
    async with _detach_lock(state, job.id):
        results = getattr(state, "app_host_detach_results", None)
        if results is None:
            results = state.app_host_detach_results = {}
        updated, answer = await _detach_once(state, job, clean=clean, last=results.get(job.id))
        results[job.id] = answer
        return updated, answer


async def _detach_once(
    state: Any, job: Any, *, clean: bool, last: Optional[dict] = None
) -> tuple[Any, dict]:
    from kiro_crew.apps.host_pods_sdk import close_job_forwards
    from kiro_crew.apps.hosts_sdk import _mark_removed, _mark_requested
    from kiro_crew.cloud import host_pod_transport as tr

    # Pod admission (``host_pods_sdk._reserve``) refuses once this mark is saved, under the
    # same launch lock, so the fresh record holds every pod admitted before it.
    fresh = await _mark_requested(state, job)
    await close_job_forwards(state, job.id)
    if fresh is None or fresh.removed_at:
        if last is not None:
            return fresh or job, dict(last)
        return fresh or job, {
            "detached": True,
            "pods_stopped": [],
            "pods_left": [],
            "cleaned": False,
            "left_behind": _left_behind(False, []),
        }
    job = fresh
    made = folder_made(job)
    transport = ae.engine_for_job(job).pod_transport(
        instance_id="", tag="", profile=job.profile, region=""
    )
    stopped: list[str] = []
    left: list[str] = []
    busy = await _drain_ups(state, job.id)
    # The transport reaches whatever the destination resolves to now: when that is another
    # account than the one attached, nothing runs there (no down, clean or connection end).
    moved = await asyncio.to_thread(ae.recipient_changed, job)
    reachable = not moved
    pending = builtins.list(job.app_pods)
    while pending:
        for name in pending:
            if not reachable:
                left.append(name)
                continue
            try:
                await asyncio.to_thread(
                    tr.run_verb, transport, "down", name, total_wait=DOWN_WAIT_SECS
                )
                stopped.append(name)
            except tr.HostPodError:
                left.append(name)
            except Exception:  # noqa: BLE001 - an unreachable host is still forgotten
                left.append(name)
                reachable = False
        # A pod reserved before the mark but saved after the first read is stopped too.
        again = await _hc()._astore(state)
        latest = await asyncio.to_thread(again.get, job.id)
        seen = set(stopped) | set(left)
        pending = [n for n in (latest.app_pods if latest else []) if n not in seen]
    # An up still running past the wait may start its pod after the down above.
    busy |= _in_flight(state, job.id)
    left.extend(n for n in stopped if n in busy and n not in left)
    stopped = [n for n in stopped if n not in busy]
    cleaned, note = False, ""
    if clean and not left and reachable:
        cleaned, note = await _clean_folder(state, job, transport)
    if not moved:
        await asyncio.to_thread(transport.close_shared)
    recover = recover_down() if left else ""
    left_behind = _left_behind(cleaned, left, made, note, recover)
    if moved:
        left_behind = f"{MOVED_TEXT.format(destination=job.profile)} {left_behind}"
    updated = await _mark_removed(state, job)
    return updated, {
        "detached": True,
        "pods_stopped": stopped,
        "pods_left": left,
        "cleaned": cleaned,
        "left_behind": left_behind,
    }


#: The longest the preflight's one run may take.
PREFLIGHT_SECS = 120
#: The least free disk a pod needs, in bytes.
MIN_FREE_BYTES = 5 * 1024**3
#: The oldest git the host job's partial clone and ``fetch --stdin`` work with.
MIN_GIT = (2, 25)
_WINDOWS_MARKS = ("is not recognized", "MINGW", "MSYS", "CYGWIN", "The system cannot find")
#: The tools the preflight says it found on which ``PATH`` (``host_pod_job_env``): the fixed
#: one a script exports (``non_login``), the user's login one alone (``login``), or neither.
TOOL_NAMES = ("git", "node", "npm", "kirocrew", "python")
_TOOL_ORIGINS = ("non_login", "login", "")


def _tool_paths(value: Any) -> dict:
    seen = value if isinstance(value, dict) else {}
    return {name: seen.get(name) if seen.get(name) in _TOOL_ORIGINS else "" for name in TOOL_NAMES}


def _git_ok(text: str) -> bool:
    import re

    found = re.search(r"(\d+)\.(\d+)", text or "")
    if not found:
        return False
    return (int(found.group(1)), int(found.group(2))) >= MIN_GIT


def read_preflight(facts: dict) -> dict:
    """The preflight answer from the host job's ``probe`` facts: what is missing, and why."""
    missing: list[str] = []
    warnings: list[str] = []
    platform = str(facts.get("platform") or "")
    if platform not in ("Linux", "Darwin"):
        missing.append(f"This host is {platform or 'unknown'}; pods run on Linux and macOS hosts.")
    if not _git_ok(str(facts.get("git") or "")):
        missing.append("Install git 2.25 or newer.")
    driver = str(facts.get("driver") or "none")
    if driver == "none" and facts.get("pod_runner") == "detached":
        missing.append(
            "Turn on lingering for the SSH user (sudo loginctl enable-linger <user>): pods "
            "on this host run as systemd user units."
            if facts.get("systemd") is True
            else "Pods need macOS or a Linux host booted with systemd."
        )
    elif driver == "none":
        missing.append(
            "Install Python 3.12 or newer, or a Kiro Crew with the pod verbs and the "
            f"{facts.get('pod_runner') or 'pod'} runner."
        )
    node = parse_node_version(str(facts.get("node") or ""))
    if node is None or not node_version_meets_floor(node) or not facts.get("npm"):
        found = f" (this host has {facts.get('node')})" if node and facts.get("npm") else ""
        missing.append(
            f"Install Node.js {format_node_version(MIN_NODE_VERSION)} or newer with npm"
            f"{found}: a pod builds its dashboard there."
        )
    free = facts.get("free_bytes")
    if isinstance(free, int) and not isinstance(free, bool) and free < MIN_FREE_BYTES:
        missing.append(f"This host has {free / 1024**3:.1f} GiB free; a pod needs about 5.")
    if facts.get("egress") is not True:
        warnings.append("This host could not reach the public repository; each up checks its own.")
    return {
        "ok": not missing,
        "reached": True,
        "code": "" if not missing else "host_not_ready",
        "platform": platform,
        "arch": str(facts.get("arch") or ""),
        "systemd": facts.get("systemd") is True,
        "linger": facts.get("linger") is True,
        "runner": str(facts.get("runner") or ""),
        "pod_runner": str(facts.get("pod_runner") or ""),
        "kirocrew": str(facts.get("kirocrew") or ""),
        "driver": driver,
        "driver_reason": str(facts.get("driver_reason") or ""),
        "python": str(facts.get("python") or ""),
        "git": str(facts.get("git") or ""),
        "node": str(facts.get("node") or ""),
        "free_gib": round(free / 1024**3, 1) if isinstance(free, int) else 0.0,
        "egress": facts.get("egress") is True,
        "tool_paths": _tool_paths(facts.get("tool_paths")),
        "folder_id": _folder_id_of(facts.get("folder_id")),
        "missing": missing,
        "warnings": warnings,
        "checked_at": time.time(),
    }


_FOLDER_ID_RE = re.compile(r"[0-9a-f]{32}\Z")


def _folder_id_of(value: Any) -> str:
    return value if isinstance(value, str) and _FOLDER_ID_RE.match(value) else ""


def folder_id(job: Any) -> str:
    """The id of the host pods folder *job*'s preflight read on the host, ``""`` when none.

    The host makes it once (``host_pod_job_probe.folder_id``), so two attachments that read
    the same id use the same folder, whatever names or addresses reached it.
    """
    attach = getattr(job, "attach", None) or {}
    preflight = attach.get("preflight")
    seen = preflight.get("folder_id") if isinstance(preflight, dict) else None
    return _folder_id_of(attach.get("folder_claimed")) or _folder_id_of(seen)


def _claim_folder(facts: dict, job: Any, jobs: list) -> dict:
    """*facts* from a preflight, with the folder claimed for *job* or the preflight refused.

    Run under the launch lock with the record store's snapshot *jobs*, so of two attachments
    of one account the first to store its preflight holds the folder (``folder_claimed``)
    and the other is refused ``already_attached`` or ``attached_for_another_app``: it runs no
    pod there, and the folder's id on it keeps any clean of either from deleting the folder.
    """
    preflight = facts.get("preflight")
    fid = _folder_id_of(preflight.get("folder_id")) if isinstance(preflight, dict) else ""
    if not fid:
        return facts
    holders = [
        other
        for other in attached_jobs(jobs)
        if other.id != job.id and _folder_id_of((other.attach or {}).get("folder_claimed")) == fid
    ]
    if not holders:
        return {**facts, "folder_claimed": fid}
    same_app = any(other.launched_by == job.launched_by for other in holders)
    code = ALREADY_ATTACHED if same_app else ATTACHED_FOR_ANOTHER_APP
    sentence = (
        "This SSH account is already attached for this app under another name; use that one."
        if same_app
        else "This SSH account is already attached for another app; detach it there first."
    )
    refused = {**_refused_preflight(code, sentence), "reached": True, "folder_id": fid}
    return {**facts, "preflight": refused}


def _refused_preflight(code: str, sentence: str, missing_command: str = "") -> dict:
    return {
        "ok": False,
        "reached": False,
        "code": code,
        "missing_command": missing_command,
        "driver": "",
        "driver_reason": "",
        "missing": [sentence],
        "warnings": [],
        "checked_at": time.time(),
    }


async def preflight(job: Any) -> dict:
    """One run on attached host *job*: what it has for pods, and which pod driver it uses.

    Never raises: a host that cannot be reached, or that lacks a POSIX shell, reads
    ``ok: false`` with a code and one sentence.
    """
    from kiro_crew.cloud import ec2
    from kiro_crew.cloud import host_pod_scripts as hps
    from kiro_crew.cloud import host_pod_transport as tr
    from kiro_crew.cloud.ssh_pod_transport import SENTENCES
    from kiro_crew.platform.interfaces_pods import PodTransportError

    transport = ae.engine_for_job(job).pod_transport(
        instance_id="", tag="", profile=job.profile, region=""
    )
    try:
        # The probe is built in the worker: it reads and compresses package files.
        result = await asyncio.to_thread(
            tr.bounded,
            lambda: transport.run(
                hps.script("probe", ec2.PUBLIC_REPO_URL), timeout_secs=PREFLIGHT_SECS
            ),
            PREFLIGHT_SECS + tr.RUN_GRACE_SECS,
            "run the preflight",
        )
    except tr.TransportTimedOut:
        return _refused_preflight("transport_timed_out", "The host did not answer in time.")
    except PodTransportError as exc:
        code, _sep, said = str(exc).partition(": ")
        sentence = said.strip() or SENTENCES.get(code, str(exc))
        return _refused_preflight(code, sentence, str(getattr(exc, "missing_command", "")))
    answer = tr.parse_result((result.stdout or "")[: tr.OUTPUT_KEPT])
    if answer is None:
        seen = (result.stdout or "") + (result.stderr or "")
        if any(mark in seen for mark in _WINDOWS_MARKS):
            return _refused_preflight(
                "platform_unsupported",
                "Windows hosts are not supported: pods need a POSIX shell on the host.",
            )
        return _refused_preflight("no_answer", "The host gave no answer to the preflight.")
    if answer.get("ok") is not True:
        code = str(answer.get("code") or "host_failed")
        detail = str(answer.get("detail") or "")
        sentence = {
            "no_tools": f"Install what this host lacks ({detail.replace('missing:', '').strip()}).",
            "no_python": "Install Python 3.7 or newer.",
        }.get(code, detail or code)
        return _refused_preflight(code, sentence)
    return read_preflight(answer)


#: Why a check ran nothing: a detach of the host has started.
BEING_DETACHED = "host_being_detached"


async def checked_preflight(state: Any, job: Any) -> dict:
    """:func:`preflight` on *job* under its detach lock (``_detach_lock``), on the record as
    it reads then: a detach that starts meanwhile waits for the probe, and one that has
    started refuses :data:`BEING_DETACHED` with nothing run, so no probe recreates the pods
    folder after a cleaning detach removed it.
    """
    async with _detach_lock(state, job.id):
        store = await _hc()._astore(state)
        fresh = await asyncio.to_thread(store.get, job.id)
        if fresh is None or fresh.removed_at or fresh.removal_requested_at:
            return _refused_preflight(BEING_DETACHED, "This host is being detached.")
        return await preflight(fresh)


def find(jobs: list, job_id: str) -> Optional[Any]:
    """The standing or removed attached host *job_id* among *jobs*."""
    return next((j for j in jobs if j.id == job_id and ae.is_attached(j)), None)


__all__ = [
    "ALREADY_ATTACHED",
    "ATTACHED_FOR_ANOTHER_APP",
    "ATTACH_LIMIT_REACHED",
    "PODS_FOLDER",
    "AttachRefused",
    "BEING_DETACHED",
    "attached_jobs",
    "checked_preflight",
    "create",
    "default_label",
    "detach",
    "detaching",
    "find",
    "folder_made",
    "preflight_facts",
    "update_facts",
]
