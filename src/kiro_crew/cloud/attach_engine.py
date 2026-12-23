"""The attach lane: a machine the owner already has, reached over SSH, as an app's host.

Nothing is launched and nothing is billed. The owner types an ssh destination on their
own page (``dashboard/handlers_hosts_attach.py``), and the machine becomes a host that
``ctx.hosts`` lists for one named app, on this lane. The record is a ``LaunchJob`` (so the
launch lock, ``app_pods`` and ``app_pod_tips`` work as for a launched host) whose
``profile`` is the destination and whose :attr:`~kiro_crew.cloud.launch_job.LaunchJob.attach`
holds the port, the preflight and the owner's acknowledgement.

The lane is core's own: :data:`ATTACH_REMOTE_PROVISIONER` is offered to apps on every
POSIX gateway whatever ``remote_provisioners`` provider is composed, so it needs no code
from an edition. Its only engine method is :meth:`AttachEngine.pod_transport`; it cannot
be launched (``ctx.hosts.launch`` refuses ``attach_only``), and removing a host detaches it
(``apps/hosts_attach.py``): the machine is never deleted, stopped or changed.
"""

from __future__ import annotations

from typing import Any

from kiro_crew.platform.interfaces import RemoteProvisioner
from kiro_crew.platform.interfaces_pods import PodTransportError

#: The lane id a record names as ``provider_id``.
ATTACH_PROVISIONER_ID = "ssh_attach"

ATTACH_REMOTE_PROVISIONER = RemoteProvisioner(
    id=ATTACH_PROVISIONER_ID,
    kind=ATTACH_PROVISIONER_ID,
    label="A machine you already have (SSH)",
    posix_only=True,
    pod_transport=("run", "forward"),
    billed_to_owner=False,
    short_label="SSH",
    attaches=True,
)


#: The one line a page shows before an attach, with ``{user}`` the remote user ``ssh -G``
#: resolves (the attach route answers it as ``remote_user``).
ATTACH_NOTICE = "A pod there runs as {user} and can read and change that user's files."
#: The same line while pods sign in with the Kiro API key saved for them (``api_key``):
#: only an attach the owner acknowledged with it is ever given that key
#: (``apps/host_pods_key.py``).
ATTACH_KEY_NOTICE = (
    "A pod there runs as {user}, can read and change that user's files, and receives "
    "the pods' Kiro API key."
)


#: The stable id of each sentence. A page renders the sentence in the owner's language from
#: its own catalogue under this id (``hosts.notices.<id>``), with :func:`notice_view`'s
#: ``notice_params``; core answers the English sentence beside it. An acknowledgment is
#: checked by id, never by comparing the sentence's words.
ATTACH_NOTICE_ID = "attach_notice"
ATTACH_KEY_NOTICE_ID = "attach_key_notice"


def attach_notice(user: str, *, key: bool) -> str:
    """The attach sentence for remote *user*: :data:`ATTACH_KEY_NOTICE` when *key*."""
    return (ATTACH_KEY_NOTICE if key else ATTACH_NOTICE).format(user=user or "the ssh user")


def attach_notice_id(*, key: bool) -> str:
    """The id of the attach sentence: :data:`ATTACH_KEY_NOTICE_ID` when *key*."""
    return ATTACH_KEY_NOTICE_ID if key else ATTACH_NOTICE_ID


def notice_view(user: str, *, key: bool) -> dict[str, Any]:
    """``{"notice", "notice_id", "notice_params"}``: the English sentence, its id and the
    values a page fills into its own translation (``{"user"}``)."""
    return {
        "notice": attach_notice(user, key=key),
        "notice_id": attach_notice_id(key=key),
        "notice_params": {"user": user or "the ssh user"},
    }


def is_attached(job: Any) -> bool:
    """Whether *job* is an attached host rather than a launch."""
    return getattr(job, "provider_id", "") == ATTACH_PROVISIONER_ID


def attach_port(job: Any) -> int:
    """The port the owner typed for *job*, or ``0`` for their configuration's own."""
    value = (getattr(job, "attach", None) or {}).get("port", 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def recipient_changed(job: Any) -> bool:
    """Whether *job*'s destination now resolves (``ssh -G``) to another SSH account than the
    one recorded at attach: the user, the host name without case, and the port when known
    (the resolved one, else the one the owner typed).

    A record without the user or host name, or a configuration that cannot be read, counts
    as changed, since nothing confirms the account. Blocking: runs ``ssh -G`` locally.
    """
    from kiro_crew.cloud import ssh_pod_transport as st

    seen = getattr(job, "attach", None)
    seen = seen if isinstance(seen, dict) else {}
    if not seen.get("user") or not seen.get("hostname"):
        return True
    try:
        now = st.read_config(str(job.profile), attach_port(job))
    except (PodTransportError, OSError):
        return True
    port = seen.get("resolved_port") or attach_port(job)
    return (
        now.user != str(seen.get("user") or "")
        or now.hostname.lower() != str(seen.get("hostname") or "").lower()
        or bool(port and now.port != port)
    )


#: The code a run or forward on an attached host reads when its destination now reaches
#: another SSH account than the one attached: nothing was run.
RECIPIENT_CHANGED = "pod_key_recipient_changed"


class RecipientChanged(PodTransportError):
    """The next SSH call would address an account other than the one the owner attached:
    nothing was run. Its text starts ``pod_key_recipient_changed:``."""


class RecipientCheckedTransport:
    """The ssh transport to one attached host that re-reads ``ssh -G`` before each run and
    forward, and refuses :data:`RECIPIENT_CHANGED` with nothing run when the destination no
    longer resolves to the account recorded at attach (:func:`recipient_changed`).

    Every caller (pod verbs, forwards, the preflight, detach) gets the check, since an
    owner may repoint an alias at any time. Anything else is the ``SshPodTransport``'s.
    """

    def __init__(self, job: Any, inner: Any) -> None:
        self._job = job
        self._inner = inner

    def _check(self) -> None:
        if recipient_changed(self._job):
            raise RecipientChanged(
                f"{RECIPIENT_CHANGED}: {self._job.profile} no longer resolves to the SSH "
                "account it was attached as; nothing was run."
            )

    def run(self, script: str, *, timeout_secs: float) -> Any:
        self._check()
        return self._inner.run(script, timeout_secs=timeout_secs)

    def forward(self, remote_port: int, *, local_port: int, ready_secs: float) -> Any:
        self._check()
        return self._inner.forward(remote_port, local_port=local_port, ready_secs=ready_secs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class AttachEngine:
    """The lane's engine for one attached host: it hands out the ssh transport."""

    def __init__(self, job: Any) -> None:
        self.job = job
        self.destination = str(job.profile)
        self.port = attach_port(job)

    def pod_transport(self, *, instance_id: str, tag: str, profile: str, region: str) -> Any:
        """The ``SshPodTransport`` to this host (``cloud/ssh_pod_transport.py``), wrapped in
        :class:`RecipientCheckedTransport`."""
        from kiro_crew.cloud.ssh_pod_transport import SshPodTransport

        del instance_id, tag, profile, region
        return RecipientCheckedTransport(self.job, SshPodTransport(self.destination, self.port))

    def provision(self, **_kwargs: Any) -> str:
        raise RuntimeError("an attached host is not launched: the owner attaches it")


def engine_for_job(job: Any) -> AttachEngine:
    return AttachEngine(job)


__all__ = [
    "ATTACH_KEY_NOTICE",
    "ATTACH_KEY_NOTICE_ID",
    "ATTACH_NOTICE",
    "ATTACH_NOTICE_ID",
    "ATTACH_PROVISIONER_ID",
    "ATTACH_REMOTE_PROVISIONER",
    "AttachEngine",
    "RECIPIENT_CHANGED",
    "RecipientChanged",
    "RecipientCheckedTransport",
    "attach_notice",
    "attach_notice_id",
    "attach_port",
    "engine_for_job",
    "is_attached",
    "notice_view",
    "recipient_changed",
]
