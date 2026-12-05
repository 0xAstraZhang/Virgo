"""Trashing and restoring a session updates late notification ownership."""

from __future__ import annotations

import pytest

from virgo.ai.types import UserMessage


def saved_conversation(make_session, title):
    session = make_session(persist=True, refresh_models=False)
    runtime, owner = session.main, session.store
    owner.append_message(UserMessage(title))
    return session, runtime, owner


@pytest.mark.parametrize("current", [True, False])
def test_trash_removes_late_notification_destination(make_session, trash, current):
    session, original, owner = saved_conversation(make_session, "saved conversation")
    path = owner.path
    if not current:
        session.new_session()
    session.trash_session(path)
    retained_entries = list(owner.entries)
    pending = list(original.wakeups)

    session.notify("late background completion", store=owner)

    assert session.runtime_for_store(owner) is None
    assert list(original.wakeups) == pending
    assert owner.entries == retained_entries
    assert not session.wakeups and not path.exists()
    assert session.runtime_for_store(session.store) is session.main


def test_restored_session_rebinds_same_id_to_new_runtime(make_session, trash):
    session, original, owner = saved_conversation(make_session, "restorable conversation")
    path = owner.path
    session.new_session()
    active = session.main
    session.trash_session(path)
    assert session.runtime_for_store(owner) is None

    # Simulate an explicit restore from the user's trash, preserving the session
    # header identity. Opening it must not revive the deleted in-process Runtime.
    trash[-1][1].rename(path.parent)
    session.open_session(path)
    restored = session.main
    assert restored is not original and restored.store.id == owner.id
    assert session.runtime_for_store(restored.store) is restored
    assert session.runtime_for_store(owner) is restored
    assert session.runtime_for_store(active.store) is active
    session.notify("completion for restored conversation", store=owner)
    assert "completion for restored conversation" in restored.wakeups[-1].text()
    assert not original.wakeups and not active.wakeups


def test_deleted_runtime_cannot_receive_stale_lookup_delivery(make_session, monkeypatch, trash):
    session, original, owner = saved_conversation(make_session, "delete before delivery commits")
    path = owner.path
    lookup = session.runtime_for_store
    deleted = False
    after_delete = []

    def stale_lookup(store):
        nonlocal deleted
        runtime = lookup(store)
        if store is owner and not deleted:
            # Force the exact stale-lookup interleaving without thread timing.
            # The session RLock also permits this from reentrant extension code.
            deleted = True
            session.trash_session(path)
            after_delete.extend(owner.entries)
        return runtime

    monkeypatch.setattr(session, "runtime_for_store", stale_lookup)
    session.notify("late completion", store=owner)

    assert deleted and not path.exists()
    assert owner.entries == after_delete
    assert not original.wakeups and not session.wakeups


def test_failed_trash_keeps_owner_without_retaining_replacement_runtime(make_session, monkeypatch):
    session, original, owner = saved_conversation(make_session, "keep this conversation")
    created = []
    session.observe_events(on_runtime_created=created.append)

    def fail(_path):
        raise PermissionError("trash unavailable")

    monkeypatch.setattr("send2trash.send2trash", fail)
    with pytest.raises(PermissionError, match="trash unavailable"):
        session.trash_session(owner.path)

    [replacement] = created
    assert replacement is not original
    assert session.runtime_for_store(replacement.store) is None
    session.notify("must not reach unactivated replacement", store=replacement.store)
    assert not replacement.wakeups
    assert session.runtime_for_store(owner) is original
    session.notify("still belongs here", store=owner)
    assert session.wakeups[-1].text().endswith("still belongs here\n</notification>")
