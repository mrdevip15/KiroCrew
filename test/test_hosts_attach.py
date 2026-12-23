"""Attached hosts: a machine the owner already has, reached over SSH, for one app.

What is pinned: an attach records a host on the attach lane for the app it names, inside
its own limit (``max_attached_per_app``), never twice for one destination; it does not
count against ``max_live_per_app`` and has no lifetime; the app lists it, runs pods on it
through the ssh transport and cannot launch on its lane; removing it detaches (each pod
stopped, the shared connection ended, the record removed) and never deletes the machine;
clean deletes the host pods folder alone, only when every pod stopped, never through a
symlink; and an unreachable host is still forgotten, with what may still run there named.

The host is a folder under ``tmp_path`` reached through a fake ``ssh`` (``fake_ssh.py``)
that runs the remote command with the local ``sh``.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fake_pod_lane import FakeHost
from fake_ssh import calls, install

from kiro_crew.apps import hosts_attach as ha
from kiro_crew.apps import hosts_sdk as hosts
from kiro_crew.cloud import attach_engine as ae
from kiro_crew.cloud import launch_job as lj
from kiro_crew.cloud import ssh_pod_transport as st
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, until_parked

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the attach lane is POSIX")

APP = "host-app"
OTHER = "other-app"
DEST = "builder@box.example.test"


class _Rows:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log_api_access(self, **kwargs: Any) -> None:
        self.rows.append(kwargs)


@pytest.fixture()
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "crew-home"))
    (tmp_path / "crew-home").mkdir()
    host = FakeHost(tmp_path / "host", tmp_path / "unused.git")
    install(tmp_path / "bin")
    log = tmp_path / "ssh.log"
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.setenv("FAKE_SSH_HOME", str(host.home))
    monkeypatch.setenv("KIROCREW_POD_BACKEND", "detached")
    monkeypatch.setenv("PYTHONPATH", str(host.site))
    for name in ("FAKE_SSH_FAIL", "FAKE_SSH_FAIL_SHARED", "FAKE_SSH_G"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(st, "control_path", lambda: "/run/fake-attach/%C")
    sink = _Rows()
    monkeypatch.setattr("kiro_crew.sel.sel", lambda: sink)
    monkeypatch.setattr(hosts, "grant_refusal", lambda _app: "")
    limits = SimpleNamespace(
        max_live_per_app=2, lifetime_hours=4, sizes=["light"], max_attached_per_app=2
    )
    monkeypatch.setattr(hosts, "_limits", lambda: limits)
    state = SimpleNamespace(
        owner_id="owner-1",
        cloud_launch_sync=True,
        cloud_launch_store=lj.LaunchJobStore(root=tmp_path / "launch-jobs"),
    )
    yield SimpleNamespace(state=state, host=host, log=log, limits=limits, rows=sink.rows)
    host.stop_all()


def _run(coro: Any) -> Any:
    return asyncio.run(asyncio.wait_for(coro, FALLBACK_TIMEOUT_SECS))


def _attach(world: Any, app: str = APP, dest: str = DEST, port: int = 0) -> Any:
    return _run(
        ha.create(
            world.state,
            app=app,
            destination=dest,
            port=port,
            label="lab",
            facts={"user": "fakeuser", "hostname": dest},
        )
    )


def test_an_attach_records_a_host_on_the_attach_lane_for_the_app(world) -> None:
    job = _attach(world, port=2222)
    fresh = world.state.cloud_launch_store.get(job.id)
    assert fresh.provider_id == ae.ATTACH_PROVISIONER_ID and fresh.launched_by == APP
    assert fresh.profile == DEST and fresh.status == lj.DONE
    assert hosts.host_view(fresh)["steps"] == []
    assert fresh.region == "" and fresh.expires_at == 0 and fresh.instance_id == ""
    assert fresh.attach["port"] == 2222 and fresh.attach["user"] == "fakeuser"
    assert ae.attach_port(fresh) == 2222
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert [h["job_id"] for h in _run(sdk.list())] == [job.id]
    other = hosts.AppHostsSDK(OTHER, http_app={"state": world.state})
    assert _run(other.list()) == []


def test_an_attach_record_is_whole_on_its_first_write(world, monkeypatch) -> None:
    """A restart after the first save leaves a usable record, not a pending one."""
    first: dict[str, dict] = {}
    save = lj.LaunchJobStore.save

    def recording(self: Any, job: Any) -> None:
        first.setdefault(job.id, job.to_dict())
        save(self, job)

    monkeypatch.setattr(lj.LaunchJobStore, "save", recording)
    job = _attach(world, port=2222)
    written = first[job.id]
    assert written["status"] == lj.DONE
    assert written["attach"]["port"] == 2222 and written["attach"]["attached_at"] > 0


def test_an_attached_host_view_says_detach_and_its_own_facts(world) -> None:
    job = _attach(world, port=2222)
    facts = {
        "hostname": "box.example",
        "host_key_checked": False,
        "via_proxy": True,
        "preflight": {"ok": True, "driver": "bootstrap", "driver_reason": "no pod verbs"},
    }
    fresh = _run(ha.update_facts(world.state, job.id, facts))
    view = hosts.host_view(fresh)
    assert view["removal"] == "detach"
    attach = view["attach"]
    assert attach["port"] == 2222 and attach["remote_user"] == "fakeuser"
    assert attach["hostname"] == "box.example" and attach["via_proxy"] is True
    assert attach["host_key_checked"] is False and attach["attached_at"] > 0
    assert attach["preflight"]["driver"] == "bootstrap"
    assert attach["preflight"]["driver_reason"] == "no pod verbs"
    launched = lj.LaunchJob(id="a" * 12, profile="p", region="r", size_key="light")
    assert hosts.host_view(launched)["removal"] == "delete"
    assert hosts.host_view(launched)["attach"] is False


def test_an_attach_has_its_own_limit_and_never_twice(world) -> None:
    _attach(world)
    with pytest.raises(ha.AttachRefused) as twice:
        _attach(world)
    assert twice.value.code == ha.ALREADY_ATTACHED
    _attach(world, dest="box-two")
    with pytest.raises(ha.AttachRefused) as limit:
        _attach(world, dest="box-three")
    assert limit.value.code == ha.ATTACH_LIMIT_REACHED
    _attach(world, app=OTHER, dest="box-four")


@pytest.mark.parametrize("typed", [DEST, "  builder@BOX.Example.TEST "])
def test_an_address_another_app_has_attached_is_refused_before_anything_is_made(
    world, typed
) -> None:
    _attach(world)
    before = sorted(j.id for j in world.state.cloud_launch_store.list())
    with pytest.raises(ha.AttachRefused) as taken:
        _attach(world, app=OTHER, dest=typed)
    assert taken.value.code == ha.ATTACHED_FOR_ANOTHER_APP and APP in taken.value.detail
    assert sorted(j.id for j in world.state.cloud_launch_store.list()) == before
    # Another port, or the same machine under another alias, is another address.
    _attach(world, app=OTHER, port=2222)
    _attach(world, app=OTHER, dest="another-alias")
    assert ha.address(" Builder@BOX.test ", 0) == ("Builder", "box.test", 0)


def test_no_machine_is_attached_while_the_owners_limits_cannot_be_read(world, monkeypatch) -> None:
    monkeypatch.setattr(hosts, "_limits", lambda: None)
    with pytest.raises(ha.AttachRefused) as unread:
        _attach(world)
    assert unread.value.code == hosts.LIMITS_UNREADABLE
    assert ha.attached_jobs(world.state.cloud_launch_store.list(), APP) == []
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert _run(sdk.limits())["max_attached_per_app"] == 0


def test_attached_hosts_do_not_count_as_launched_and_have_no_lifetime(world) -> None:
    job = _attach(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    limits = _run(sdk.limits())
    assert limits["live"] == 0 and limits["attached"] == 1
    assert limits["max_attached_per_app"] == 2
    assert not hosts.is_live(job, APP)
    assert _run(hosts.expire_hosts(world.state, now=10**12)) == []
    assert not world.state.cloud_launch_store.get(job.id).removed_at


def test_the_lane_is_offered_and_cannot_be_launched(world) -> None:
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    assert ae.ATTACH_PROVISIONER_ID in [r["id"] for r in _run(sdk.providers())]
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(sdk.launch(ae.ATTACH_PROVISIONER_ID, "", "", "light"))
    assert caught.value.code == hosts.ATTACH_ONLY


def test_a_pod_verb_on_an_attached_host_goes_over_ssh(world) -> None:
    job = _attach(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.app_pods = ["p1"]
    world.state.cloud_launch_store.save(fresh)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.pod(job.id, "status", "p1"))
    assert view["phase"] == "" and view["status"] == "down"
    ran = [argv for argv in calls(world.log) if "-G" not in argv]
    # The read's script and the forward its answer comes back on both go to the host.
    assert ran and all(argv[argv.index("--") + 1] == DEST for argv in ran)


def _with_pod(world: Any) -> Any:
    job = _attach(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.app_pods = ["p1"]
    world.state.cloud_launch_store.save(fresh)
    (world.host.home / "kirocrew-host-pods" / "pods" / "p1").mkdir(parents=True)
    return fresh


def test_removing_an_attached_host_detaches_it(world) -> None:
    job = _with_pod(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.remove(job.id))
    assert view["removed_at"] > 0
    assert view["pods_stopped"] == ["p1"] and "kirocrew-host-pods" in view["left_behind"]
    assert view["pods_left"] == [] and view["cleaned"] is False
    assert not (world.host.home / "kirocrew-host-pods" / "pods" / "p1").exists()
    assert (world.host.home / "kirocrew-host-pods").is_dir()
    seen = calls(world.log)
    assert any("-O" in argv and "exit" in argv for argv in seen)


def test_clean_deletes_the_host_pods_folder_and_nothing_else(world) -> None:
    job = _with_pod(world)
    (world.host.home / "keep.txt").write_text("mine\n", encoding="utf-8")
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["pods_stopped"] == ["p1"] and info["cleaned"] is True
    assert not (world.host.home / "kirocrew-host-pods").exists()
    assert (world.host.home / "keep.txt").read_text(encoding="utf-8") == "mine\n"
    assert info["left_behind"] == "Nothing this product made is left on the host."


def _unreadable_record(world: Any) -> None:
    root = world.state.cloud_launch_store._root
    root.mkdir(parents=True, exist_ok=True)
    (root / ("f" * 12 + ".json")).write_text("{not json", encoding="utf-8")


def test_an_attach_waits_while_a_launch_record_cannot_be_read(world) -> None:
    _unreadable_record(world)
    with pytest.raises(ha.AttachRefused) as caught:
        _attach(world)
    assert caught.value.code == hosts.LAUNCH_RECORD_UNREADABLE
    assert ha.attached_jobs(world.state.cloud_launch_store.list()) == []


def test_clean_keeps_the_folder_while_a_launch_record_cannot_be_read(world) -> None:
    job = _with_pod(world)
    _unreadable_record(world)
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"] is False and ha.UNREADABLE_TEXT in info["left_behind"]
    assert (world.host.home / "kirocrew-host-pods").is_dir()


@pytest.mark.parametrize("app", [APP, OTHER])
def test_clean_keeps_a_folder_shared_through_another_ssh_alias(world, app, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_G", "user fakeuser\nhostname box.example.test\nport 2222\n")
    facts = {"user": "fakeuser", "hostname": "box.example.test", "resolved_port": 2222}
    job = _with_pod(world)
    job = _run(ha.update_facts(world.state, job.id, facts))
    # Attached while the alias resolved elsewhere; the owner's ssh config changed since.
    other = _run(
        ha.create(
            world.state,
            app=app,
            destination="second-alias",
            label="",
            port=2222,
            facts={**facts, "hostname": "elsewhere.test"},
        )
    )
    other = _run(ha.update_facts(world.state, other.id, {"hostname": "BOX.example.test"}))
    other.app_pods = ["p2"]
    world.state.cloud_launch_store.save(other)
    pods = world.host.home / "kirocrew-host-pods" / "pods"
    (pods / "p2").mkdir()

    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at and info["pods_stopped"] == ["p1"]
    assert not info["cleaned"] and (pods / "p2").is_dir() and not (pods / "p1").exists()
    assert "another attachment" in info["left_behind"]
    assert world.state.cloud_launch_store.get(other.id).app_pods == ["p2"]
    _, last = _run(ha.detach(world.state, other, clean=True))
    assert last["cleaned"] and not pods.parent.exists()


@pytest.mark.parametrize(
    ("app", "code"), [(APP, ha.ALREADY_ATTACHED), (OTHER, ha.ATTACHED_FOR_ANOTHER_APP)]
)
def test_a_second_alias_of_an_attached_ssh_account_is_refused(world, app, code) -> None:
    """Pods on one SSH account share its pods folder and their names: one attachment each."""
    facts = {"user": "fakeuser", "hostname": "box.example.test", "resolved_port": 22}
    _run(ha.create(world.state, app=APP, destination=DEST, port=0, label="", facts=facts))
    before = sorted(j.id for j in world.state.cloud_launch_store.list())
    with pytest.raises(ha.AttachRefused) as caught:
        _run(
            ha.create(
                world.state,
                app=app,
                destination="second-alias",
                port=0,
                label="",
                facts={**facts, "hostname": "BOX.Example.test"},
            )
        )
    assert caught.value.code == code
    assert sorted(j.id for j in world.state.cloud_launch_store.list()) == before
    other_port = {**facts, "resolved_port": 2222}
    _run(ha.create(world.state, app=app, destination="third", port=0, label="", facts=other_port))


def _checked(world: Any, job: Any) -> Any:
    """The preflight of *job* on the fake host, stored as the check route stores it."""
    seen = _run(ha.checked_preflight(world.state, job))
    return _run(ha.update_facts(world.state, job.id, ha.preflight_facts(seen)))


def test_one_account_reached_by_a_name_and_an_address_is_one_folder(world) -> None:
    """``ssh -G`` gives two host names, but the host's folder has one id: the first claims it."""
    first = _checked(world, _attach(world))
    fid = ha.folder_id(first)
    assert len(fid) == 32 and first.attach["folder_claimed"] == fid
    other = _attach(world, app=OTHER, dest="192.0.2.10")
    other = _checked(world, other)
    assert other.attach["preflight"]["code"] == ha.ATTACHED_FOR_ANOTHER_APP
    assert ha.folder_id(other) == fid and "folder_claimed" not in other.attach
    # The first keeps its claim on a later check, and neither clean deletes the folder.
    assert _checked(world, first).attach["preflight"]["code"] != ha.ATTACHED_FOR_ANOTHER_APP
    pods = world.host.home / "kirocrew-host-pods"
    _, info = _run(ha.detach(world.state, world.state.cloud_launch_store.get(first.id), clean=True))
    assert not info["cleaned"] and "another attachment" in info["left_behind"] and pods.is_dir()


def test_a_clean_refuses_a_folder_whose_id_is_not_the_attachments(world) -> None:
    job = _checked(world, _with_pod(world))
    (world.host.home / "kirocrew-host-pods" / "folder-id").write_text("c" * 32, encoding="utf-8")
    _, info = _run(ha.detach(world.state, world.state.cloud_launch_store.get(job.id), clean=True))
    assert not info["cleaned"] and (world.host.home / "kirocrew-host-pods").is_dir()


@pytest.mark.parametrize(
    "different", [{"user": "other"}, {"hostname": "other.test"}, {"resolved_port": 2222}]
)
def test_another_ssh_account_does_not_prevent_clean(world, different) -> None:
    job = _attach(world)
    job = _run(ha.update_facts(world.state, job.id, {"resolved_port": 22}))
    other = _attach(world, app=OTHER, dest="second-alias")
    _run(ha.update_facts(world.state, other.id, {"resolved_port": 22, **different}))
    _, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"]


def test_detach_stops_a_pod_reserved_after_the_callers_snapshot(world) -> None:
    from kiro_crew.apps import host_pods_sdk as pods

    job = _attach(world)
    assert _run(pods._reserve(world.state, job.id, "p1", hosts._Row("hosts.pod")))
    pods._pending_names(world.state).discard((job.id, "p1"))  # its up has ended
    (world.host.home / "kirocrew-host-pods" / "pods" / "p1").mkdir(parents=True)
    _, info = _run(ha.detach(world.state, job))
    assert info["pods_stopped"] == ["p1"]


def _rebuild_in_flight(world: Any, monkeypatch: Any, *, ends: bool) -> tuple[Any, list]:
    """A pod with a rebuild admitted before the detach; *ends* says whether it ends."""
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)
    assert not _run(pods._reserve(world.state, job.id, "p1", hosts._Row("hosts.pod")))
    downs: list = []
    real = tr.run_verb

    def _verb(transport: Any, verb: str, name: str, **kw: Any) -> Any:
        downs.append((verb, name, (job.id, name) in pods._pending_names(world.state)))
        return real(transport, verb, name, **kw)

    async def _tick() -> None:
        if ends:
            pods._pending_names(world.state).discard((job.id, "p1"))

    monkeypatch.setattr(tr, "run_verb", _verb)
    monkeypatch.setattr(ha, "_up_tick", _tick)
    if not ends:
        monkeypatch.setattr(ha, "UP_DRAIN_SECS", 0)
    return job, downs


def test_detach_stops_a_pod_only_after_a_rebuild_admitted_before_it_ends(
    world, monkeypatch
) -> None:
    job, downs = _rebuild_in_flight(world, monkeypatch, ends=True)
    _, info = _run(ha.detach(world.state, job))
    assert downs == [("down", "p1", False)]
    assert info["pods_stopped"] == ["p1"] and info["pods_left"] == []


def test_detach_names_a_pod_whose_rebuild_outlasts_the_wait_as_maybe_running(
    world, monkeypatch
) -> None:
    job, _downs = _rebuild_in_flight(world, monkeypatch, ends=False)
    _, info = _run(ha.detach(world.state, job))
    assert info["pods_stopped"] == [] and info["pods_left"] == ["p1"]
    assert "p1 could not be stopped" in info["left_behind"]


def test_detach_closes_pod_admission_before_it_stops_pods(world, monkeypatch) -> None:
    from kiro_crew.apps import host_pods_sdk as pods

    async def reserve_during_detach(state, job_id):
        with pytest.raises(hosts.AppHostRefused) as caught:
            await pods._reserve(state, job_id, "late", hosts._Row("hosts.pod"))
        assert caught.value.code == pods.HOST_NOT_READY

    monkeypatch.setattr(pods, "close_job_forwards", reserve_during_detach)
    updated, _ = _run(ha.detach(world.state, _attach(world)))
    assert updated.removed_at


def test_detach_stops_a_pod_saved_while_it_stopped_the_others(world, monkeypatch) -> None:
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)
    real = tr.run_verb
    downs: list[str] = []

    def down(transport, verb, name, **kwargs):
        downs.append(name)
        if name == "p1":
            # A reservation admitted before the removal mark, saved only now.
            fresh = world.state.cloud_launch_store.get(job.id)
            fresh.app_pods = [*fresh.app_pods, "p2"]
            world.state.cloud_launch_store.save(fresh)
            (world.host.home / "kirocrew-host-pods" / "pods" / "p2").mkdir()
        return real(transport, verb, name, **kwargs)

    monkeypatch.setattr(tr, "run_verb", down)
    _, info = _run(ha.detach(world.state, job))
    assert downs == ["p1", "p2"] and info["pods_stopped"] == ["p1", "p2"]


def test_a_stop_the_host_job_refused_keeps_the_pod_and_its_folder(world, monkeypatch) -> None:
    """The job answers ``down_failed`` unless ``pod down`` said stopped or reclaimed."""
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)

    def down(*_a, **_k):
        raise tr.HostPodError("down_failed", "pod down did not report stopped or reclaimed")

    monkeypatch.setattr(tr, "run_verb", down)
    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at and info["pods_left"] == ["p1"] and info["pods_stopped"] == []
    assert info["cleaned"] is False
    assert (world.host.home / "kirocrew-host-pods" / "pods" / "p1").is_dir()


def test_clean_refuses_a_symlinked_pods_folder(world, tmp_path) -> None:
    job = _attach(world)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "precious").write_text("x\n", encoding="utf-8")
    (world.host.home / "kirocrew-host-pods").symlink_to(target)
    _updated, info = _run(ha.detach(world.state, job, clean=True))
    assert info["cleaned"] is False and (target / "precious").exists()


def test_an_unreachable_host_is_still_forgotten_and_says_what_may_run(world, monkeypatch) -> None:
    job = _with_pod(world)
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at > 0 and info["pods_left"] == ["p1"] and info["cleaned"] is False
    assert "p1" in info["left_behind"] and ha.recover_down() in info["left_behind"]
    # The host job's own down, with the attach lane's confinement: never the bare CLI,
    # which reaches the machine user's ordinary pods.
    assert "KCHP_CONFINE=1" in info["left_behind"] and "/job-" in info["left_behind"]
    assert "kirocrew pod down" not in info["left_behind"]


def test_the_recovery_command_runs_the_job_the_host_has(world, tmp_path) -> None:
    """A host the detach could not reach may hold an older job than this gateway's."""
    import subprocess

    job_dir = world.host.home / "kirocrew-host-pods" / "job-0123older"
    job_dir.mkdir(parents=True)
    seen = tmp_path / "seen.txt"
    (job_dir / "host_pod_job.py").write_text(
        "import os, sys\n"
        f"open({str(seen)!r}, 'w').write(' '.join(sys.argv[1:]) + ' '"
        " + os.environ['KCHP_CONFINE'])\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        ["sh", "-c", ha.recover_down().replace("python3", sys.executable, 1) + " p1"],
        env={**os.environ, "HOME": str(world.host.home)},
        capture_output=True,
        encoding="utf-8",
        timeout=FALLBACK_TIMEOUT_SECS,
    )
    assert done.returncode == 0, done.stderr
    assert seen.read_text(encoding="utf-8") == "down p1 1"


def test_detach_runs_nothing_on_a_host_its_alias_no_longer_reaches(world, monkeypatch) -> None:
    """The alias now resolves to another account: no down, clean or connection end there."""
    job = _with_pod(world)
    monkeypatch.setenv("FAKE_SSH_G", "user fakeuser\nhostname other-box.test\nport 22\n")
    updated, info = _run(ha.detach(world.state, job, clean=True))
    assert updated.removed_at and info["pods_left"] == ["p1"] and info["pods_stopped"] == []
    assert info["cleaned"] is False and "no longer resolves" in info["left_behind"]
    assert (world.host.home / "kirocrew-host-pods" / "pods" / "p1").is_dir()
    assert all("-G" in argv for argv in calls(world.log))


def test_a_second_detach_waits_for_the_first_and_runs_no_down(world, monkeypatch) -> None:
    from kiro_crew.cloud import host_pod_transport as tr

    job = _with_pod(world)
    real = tr.run_verb
    downs: list[str] = []

    def down(transport, verb, name, **kwargs):
        downs.append(name)
        return real(transport, verb, name, **kwargs)

    async def _drain(_state: Any, _job_id: str) -> set:
        await asyncio.sleep(0)  # the other caller runs here
        return set()

    monkeypatch.setattr(tr, "run_verb", down)
    monkeypatch.setattr(ha, "_drain_ups", _drain)

    async def _both() -> list:
        return await asyncio.gather(
            ha.detach(world.state, job, clean=True), ha.detach(world.state, job)
        )

    (first, info), (second, _again) = _run(_both())
    assert downs == ["p1"] and info["pods_stopped"] == ["p1"] and info["cleaned"]
    assert first.removed_at and second.removed_at


def test_a_detach_that_waited_gets_the_first_ones_pods_left(world, monkeypatch) -> None:
    """The waiting caller (the owner after the app, say) learns which pods still run."""
    job = _with_pod(world)
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")

    async def _drain(_state: Any, _job_id: str) -> set:
        await asyncio.sleep(0)  # the other caller starts waiting here
        return set()

    monkeypatch.setattr(ha, "_drain_ups", _drain)

    async def _both() -> list:
        return await asyncio.gather(ha.detach(world.state, job), ha.detach(world.state, job))

    (_first, info), (_second, again) = _run(_both())
    assert info["pods_left"] == ["p1"]
    assert again == info


def test_a_pod_verb_runs_nothing_where_the_alias_now_reaches_another_account(
    world, monkeypatch
) -> None:
    job = _with_pod(world)
    monkeypatch.setenv("FAKE_SSH_G", "user fakeuser\nhostname other-box.test\nport 22\n")
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    with pytest.raises(Exception) as caught:
        _run(sdk.pod(job.id, "status", "p1"))
    assert ae.RECIPIENT_CHANGED in str(caught.value)
    assert all("-G" in argv for argv in calls(world.log))


def test_a_preflight_runs_nothing_where_the_alias_now_reaches_another_account(
    world, monkeypatch
) -> None:
    job = _attach(world)
    monkeypatch.setenv("FAKE_SSH_G", "user someone-else\nhostname %s\nport 22\n" % DEST)
    seen = _run(ha.checked_preflight(world.state, job))
    assert seen["ok"] is False and seen["code"] == ae.RECIPIENT_CHANGED
    assert all("-G" in argv for argv in calls(world.log))


def test_a_check_runs_nothing_once_a_detach_has_started(world) -> None:
    job = _attach(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.removal_requested_at = 1.0
    world.state.cloud_launch_store.save(fresh)
    seen = _run(ha.checked_preflight(world.state, job))
    assert seen["code"] == ha.BEING_DETACHED and calls(world.log) == []


def test_a_detach_waits_for_a_check_already_running(world, monkeypatch) -> None:
    job = _attach(world)
    order: list[str] = []
    gates: dict = {}

    async def _probe(_job: Any) -> dict:
        order.append("probe-start")
        gates["started"].set()
        await gates["release"].wait()
        order.append("probe-end")
        return {"ok": True, "code": ""}

    real = ha._detach_once

    async def _once(*args: Any, **kwargs: Any) -> Any:
        order.append("detach")
        return await real(*args, **kwargs)

    monkeypatch.setattr(ha, "preflight", _probe)
    monkeypatch.setattr(ha, "_detach_once", _once)

    async def _both() -> list:
        gates.update(started=asyncio.Event(), release=asyncio.Event())
        check = asyncio.ensure_future(ha.checked_preflight(world.state, job))
        await gates["started"].wait()
        gone = asyncio.ensure_future(ha.detach(world.state, job))
        # The detach is parked on the lock the probe holds: it never reaches _detach_once.
        await until_parked(ha._detach_lock(world.state, job.id))
        assert order == ["probe-start"]
        gates["release"].set()
        return await asyncio.gather(check, gone)

    _run(_both())
    assert order == ["probe-start", "probe-end", "detach"]


def test_the_sweep_leaves_a_host_a_detach_is_working_on(world) -> None:
    job = _with_pod(world)
    fresh = world.state.cloud_launch_store.get(job.id)
    fresh.removal_requested_at = 1.0
    world.state.cloud_launch_store.save(fresh)

    async def _sweep_while_detaching() -> list:
        async with ha._detach_lock(world.state, job.id):
            assert ha.detaching(world.state, job.id)
            return await asyncio.wait_for(hosts.expire_hosts(world.state, now=10**9), 30)

    assert _run(_sweep_while_detaching()) == []
    assert not world.state.cloud_launch_store.get(job.id).removed_at
    assert world.rows == []


# ── the preflight ──


def test_the_preflight_reads_the_host_over_ssh_and_names_its_driver(world) -> None:
    job = _attach(world)
    seen = _run(ha.preflight(job))
    assert seen["driver"] == "installed" and "detached runner" in seen["driver_reason"]
    assert seen["platform"] in ("Linux", "Darwin") and seen["runner"] == "detached"
    assert isinstance(seen["missing"], list) and seen["checked_at"] > 0


def test_the_preflight_builds_its_probe_off_the_event_loop(world, monkeypatch) -> None:
    from kiro_crew.cloud import host_pod_scripts as hps

    on_loop: list[bool] = []
    build = hps.script

    def watched(*args: Any, **kwargs: Any) -> str:
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return build(*args, **kwargs)

    monkeypatch.setattr(hps, "script", watched)
    _run(ha.preflight(_attach(world)))
    assert on_loop == [False]


def test_a_preflight_that_cannot_connect_names_why(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "Host key verification failed.")
    seen = _run(ha.preflight(_attach(world)))
    assert seen["ok"] is False and seen["code"] == st.HOST_KEY_UNKNOWN
    assert "known hosts" in seen["missing"][0]


def test_a_windows_host_is_refused_clearly(world, monkeypatch) -> None:
    from kiro_crew.platform.interfaces_pods import PodRunResult

    class _Windows:
        def run(self, script: str, *, timeout_secs: float) -> PodRunResult:
            return PodRunResult(
                1, "", "'exec' is not recognized as an internal or external command"
            )

    monkeypatch.setattr(
        ae, "engine_for_job", lambda job: SimpleNamespace(pod_transport=lambda **k: _Windows())
    )
    seen = _run(ha.preflight(_attach(world)))
    assert seen["code"] == "platform_unsupported" and "Windows" in seen["missing"][0]


# ── a host that cannot run pods ──


@pytest.mark.parametrize(
    ("preflight", "can"),
    [
        ({"ok": False, "driver": "none", "missing": ["Install Python 3.12 or newer."]}, False),
        ({}, False),
        ({"ok": True, "driver": "bootstrap", "missing": []}, True),
    ],
)
def test_up_is_refused_before_anything_is_sent_when_the_preflight_failed(
    world, preflight, can
) -> None:
    job = _attach(world)
    fresh = _run(ha.update_facts(world.state, job.id, {"preflight": preflight}))
    assert hosts.host_view(fresh)["can_run_pods"] is can
    if can:
        return
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    with pytest.raises(hosts.AppHostRefused) as caught:
        _run(sdk.pod(job.id, "up", "p1", checkout="/nowhere", commit="a" * 40))
    assert caught.value.code == "host_cannot_run_pods"
    assert calls(world.log) == [] and world.state.cloud_launch_store.get(job.id).app_pods == []
    if preflight:
        assert "Python 3.12" in str(caught.value)


def test_a_launched_host_with_a_pod_lane_can_run_pods(world) -> None:
    launched = lj.LaunchJob(id="b" * 12, profile="p", region="r", size_key="light")
    launched.provider_id = "aws_ec2"
    assert hosts.host_view(launched)["can_run_pods"] is True


# ── what a detach says is left ──


def test_removing_an_attached_host_answers_what_stays_on_it(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    job = _attach(world)
    sdk = hosts.AppHostsSDK(APP, http_app={"state": world.state})
    view = _run(sdk.remove(job.id))
    assert view["removal"] == "detach" and view["removed_at"] > 0
    assert view["left_behind"] == ha.NOTHING_MADE
    assert view["pods_stopped"] == [] and view["pods_left"] == [] and view["cleaned"] is False


def test_a_host_never_reached_says_nothing_is_left(world, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    job = _attach(world)
    preflight = _run(ha.preflight(job))
    assert preflight["reached"] is False
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(preflight)))
    _updated, info = _run(ha.detach(world.state, fresh))
    assert info["left_behind"] == ha.NOTHING_MADE and info["pods_left"] == []


def test_a_host_a_preflight_reached_still_names_the_folder(world, monkeypatch) -> None:
    job = _attach(world)
    preflight = _run(ha.preflight(job))
    assert preflight["reached"] is True
    _run(ha.update_facts(world.state, job.id, ha.preflight_facts(preflight)))
    # A later check that cannot connect does not forget the folder is there.
    monkeypatch.setenv("FAKE_SSH_FAIL", "ssh: connect to host box port 22: Connection timed out")
    later = _run(ha.preflight(job))
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(later)))
    assert ha.folder_made(fresh)
    _updated, info = _run(ha.detach(world.state, fresh))
    assert "kirocrew-host-pods stays on the host" in info["left_behind"]


# ── names ──


@pytest.mark.parametrize(
    ("dest", "user", "port", "label"),
    [
        ("box.example.test", "dev", 0, "dev@box.example.test"),
        ("builder@box.example.test", "", 2222, "builder@box.example.test:2222"),
        ("kc-alias", "", 0, "kc-alias"),
    ],
)
def test_an_attached_host_is_named_by_its_destination_and_user(world, dest, user, port, label):
    job = _run(
        ha.create(world.state, app=APP, destination=dest, port=port, label="", facts={"user": user})
    )
    view = hosts.host_view(world.state.cloud_launch_store.get(job.id))
    assert view["label"] == label
    assert view["attach"]["destination"] == dest and view["attach"]["remote_user"] == user


def test_the_owners_own_label_is_kept(world) -> None:
    view = hosts.host_view(_attach(world))
    assert view["label"] == "lab" and view["attach"]["destination"] == DEST


@pytest.mark.parametrize("code", ["transport_timed_out", "no_answer"])
def test_a_preflight_answer_lost_after_sending_keeps_the_folder_sentence(world, code) -> None:
    job = _attach(world)
    lost = {"ok": False, "reached": False, "code": code, "missing": ["x"]}
    fresh = _run(ha.update_facts(world.state, job.id, ha.preflight_facts(lost)))
    _updated, info = _run(ha.detach(world.state, fresh))
    assert info["left_behind"] != ha.NOTHING_MADE and "kirocrew-host-pods" in info["left_behind"]


def test_an_attached_hosts_pod_parts_read_no_deployment_lane(monkeypatch) -> None:
    """Listing attached hosts reads them on the event loop: no cloud configuration file read."""
    from kiro_crew.apps import host_pods_sdk as pods
    from kiro_crew.cloud.attach_engine import ATTACH_PROVISIONER_ID
    from kiro_crew.platform import provisioner_listing

    def _listed() -> list:
        raise AssertionError("the deployment's lanes were listed")

    monkeypatch.setattr(provisioner_listing, "offered_provisioners", _listed)
    assert pods.lane_pod_parts(ATTACH_PROVISIONER_ID) == ("run", "forward")
