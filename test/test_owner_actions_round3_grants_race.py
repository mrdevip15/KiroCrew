"""A cold read of the grants racing a revoke never brings the revoked grant back."""

from __future__ import annotations

import threading
from typing import Any

from kiro_crew.owner_actions import grants

KEY = b"k" * 32


def test_a_cold_read_racing_a_revoke_does_not_publish_the_older_snapshot(tmp_path) -> None:
    path = tmp_path / grants.STORE_NAME
    made = grants.GrantStore(path, key_source=lambda: KEY).add(
        "fleet-app", "host.attach", {"destination": "*@box"}, 1, None
    )
    store = grants.GrantStore(path, key_source=lambda: KEY)
    read_done, go = threading.Event(), threading.Event()
    real_mac = store._mac
    calls = {"n": 0}

    def mac(rec: dict[str, Any]) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # The cold read has the file's grants in hand and has not published them yet.
            read_done.set()
            if not go.wait(30):
                raise AssertionError("the test never let the cold read go on")
        return real_mac(rec)

    store._mac = mac  # type: ignore[method-assign]
    reader = threading.Thread(target=store.live)
    reader.start()
    assert read_done.wait(5)
    gone: list[int] = []
    revoker = threading.Thread(target=lambda: gone.append(store.revoke(grant_id=made["id"])))
    revoker.start()
    # Room for an unserialized revoke to finish before the cold read publishes.
    revoker.join(2)
    go.set()
    reader.join(5)
    revoker.join(5)
    assert gone == [1]
    assert [g["id"] for g in store.live()] == []
    assert grants.GrantStore(path, key_source=lambda: KEY).live() == []
