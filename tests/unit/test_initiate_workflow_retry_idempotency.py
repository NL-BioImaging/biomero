"""Regression tests for idempotent initiate_workflow retries (#128)."""

from eventsourcing.persistence import IntegrityError

from biomero.database import EngineManager
from biomero.eventsourcing import WorkflowTracker


def test_initiate_workflow_retry_after_save_creates_no_orphan(monkeypatch):
    """A conflict raised after WorkflowInitiated is saved must not create a second workflow."""
    app = WorkflowTracker(env={"PERSISTENCE_MODULE": "eventsourcing.popo"})
    orig_commit = EngineManager.safe_commit
    calls = {"n": 0}

    def flaky_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            raise IntegrityError("simulated post-save projection conflict")
        return orig_commit()

    monkeypatch.setattr(EngineManager, "safe_commit", staticmethod(flaky_commit))

    wf_id = app.initiate_workflow("wf-one", "desc", user=1, group=2)

    assert calls["n"] == 2
    saved = app.repository.get(wf_id)
    assert saved.name == "wf-one"
    # Only a single WorkflowInitiated notification should exist (no orphan workflow).
    notifications = app.notification_log.select(start=1, limit=10)
    assert len(notifications) == 1
    assert notifications[0].originator_id == wf_id


def test_initiate_workflow_retry_before_save_reuses_same_id(monkeypatch):
    """A conflict raised before save persists still succeeds on retry with the same UUID."""
    app = WorkflowTracker(env={"PERSISTENCE_MODULE": "eventsourcing.popo"})
    orig_save = app.save
    seen_ids = []

    def flaky_save(agg):
        seen_ids.append(agg.id)
        if len(seen_ids) == 1:
            raise IntegrityError("simulated pre-save conflict")
        return orig_save(agg)

    monkeypatch.setattr(app, "save", flaky_save)

    wf_id = app.initiate_workflow("wf-two", "desc", user=3, group=4)

    assert len(seen_ids) == 2
    assert seen_ids[0] == seen_ids[1] == wf_id
    assert app.repository.get(wf_id).name == "wf-two"
