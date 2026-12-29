# -*- coding: utf-8 -*-
# Copyright 2026 Torec Luik
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for analytics projection versioning, catch-up, and per-projection logging (#171)."""
from datetime import datetime, timezone
import logging

from sqlalchemy import text

from biomero import SlurmClient
from biomero.constants import workflow_status as wfs
from biomero.database import (
    ANALYTICS_PROJECTION_VERSION,
    ANALYTICS_PROJECTION_VERSION_KEY,
    AnalyticsProjectionMetadata,
    EngineManager,
    JobProgressView,
    JobView,
    TaskExecution,
    WorkflowProgressView,
)
from biomero.eventsourcing import WorkflowTracker


def _create_sample_workflow(client):
    """Record a realistic multi-event workflow in the event store."""
    tracker = client.workflowTracker
    wf_id = tracker.initiate_workflow("wf-test", "projection version test", 1, 2)
    task_id = tracker.add_task_to_workflow(wf_id, "cellpose", "1.0", ["img1"], {})
    tracker.start_task(task_id)
    tracker.add_job_id(task_id, 4242)
    tracker.update_task_status(task_id, "RUNNING")
    tracker.update_task_progress(task_id, "50%")
    tracker.complete_task(task_id, "done")
    tracker.complete_workflow(wf_id)
    return wf_id, task_id


def _count_stored_events(observer) -> int:
    with observer.connect() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM workflowtracker_events")
        ).scalar()


def test_fresh_database_has_no_stored_version_and_needs_rebuild(tracking_database):
    make_client, _ = tracking_database
    client = make_client(True)

    assert client.get_stored_projection_version() is None
    assert client.needs_analytics_rebuild() is True

    client.track_workflows = False
    assert client.needs_analytics_rebuild() is False


def test_forced_rebuild_stores_projection_version(tracking_database, caplog):
    make_client, observer = tracking_database
    client = make_client(True)
    wf_id, _ = _create_sample_workflow(client)
    total_events = _count_stored_events(observer)

    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(reset_tables=True)

    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION
    assert client.needs_analytics_rebuild() is False

    # Views are populated after rebuild
    with observer.connect() as conn:
        row = conn.execute(
            WorkflowProgressView.__table__.select().where(
                WorkflowProgressView.workflow_id == wf_id
            )
        ).one()
        assert row.status == wfs.DONE
        meta = conn.execute(
            AnalyticsProjectionMetadata.__table__.select().where(
                AnalyticsProjectionMetadata.key == ANALYTICS_PROJECTION_VERSION_KEY
            )
        ).one()
        assert meta.version == ANALYTICS_PROJECTION_VERSION

    # Per-projection start, event count, and duration are logged at INFO
    messages = [r.message for r in caplog.records if r.levelno == logging.INFO]
    for name in ("JobAccounting", "JobProgress", "WorkflowProgress", "WorkflowAnalytics"):
        assert any(name in msg and "Starting" in msg for msg in messages), (
            f"Missing start INFO log for {name}: {messages}"
        )
        assert any(
            name in msg and f"{total_events} event" in msg and "s" in msg
            for msg in messages
        ), f"Missing completion INFO log with event count & duration for {name}: {messages}"


def test_rebuild_if_outdated_rebuilds_only_when_version_differs(
    tracking_database, caplog
):
    make_client, observer = tracking_database
    client = make_client(True)
    wf_id, _ = _create_sample_workflow(client)

    # First init on legacy/unversioned DB triggers automatic rebuild
    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(
            reset_tables=False, catch_up=True, rebuild_if_outdated=True
        )
    assert any("Dropped view tables successfully" in r.message for r in caplog.records)
    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION

    # Second init with matching version does NOT drop tables
    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(
            reset_tables=False, catch_up=True, rebuild_if_outdated=True
        )
    assert not any(
        "Dropped view tables successfully" in r.message for r in caplog.records
    )

    # Downgrade stored version to simulate a code upgrade requiring rebuild
    with observer.begin() as conn:
        conn.execute(
            AnalyticsProjectionMetadata.__table__.update()
            .where(AnalyticsProjectionMetadata.key == ANALYTICS_PROJECTION_VERSION_KEY)
            .values(
                version=ANALYTICS_PROJECTION_VERSION - 1,
                updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
    assert client.needs_analytics_rebuild() is True

    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(
            reset_tables=False, catch_up=True, rebuild_if_outdated=True
        )
    assert any("Dropped view tables successfully" in r.message for r in caplog.records)
    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION
    with observer.connect() as conn:
        row = conn.execute(
            WorkflowProgressView.__table__.select().where(
                WorkflowProgressView.workflow_id == wf_id
            )
        ).one()
        assert row.status == wfs.DONE


def test_forced_rebuild_still_drops_when_version_matches(tracking_database, caplog):
    make_client, _ = tracking_database
    client = make_client(True)
    _create_sample_workflow(client)
    client.initialize_analytics_system(reset_tables=True)
    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION

    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(reset_tables=True)
    assert any("Dropped view tables successfully" in r.message for r in caplog.records)
    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION


def test_init_without_drop_catches_up_interrupted_rebuild(tracking_database, caplog):
    make_client, observer = tracking_database
    client = make_client(True)
    wf_id, task_id = _create_sample_workflow(client)
    client.initialize_analytics_system(reset_tables=True)
    total_events = _count_stored_events(observer)
    assert total_events >= 6

    # Simulate an interrupted rebuild:
    # - WorkflowProgress stopped partway through (position 2, stale row)
    # - WorkflowAnalytics did not replay any events yet (no tracking row, empty table)
    # - JobAccounting and JobProgress finished completely
    halfway_pos = 2
    wf_tracking = client.wfProgress.recorder.tracking_table_name
    analytics_tracking = client.workflowAnalytics.recorder.tracking_table_name
    with observer.begin() as conn:
        conn.execute(
            text(f"UPDATE {wf_tracking} SET notification_id = :pos"),
            {"pos": halfway_pos},
        )
        conn.execute(
            WorkflowProgressView.__table__.update()
            .where(WorkflowProgressView.workflow_id == wf_id)
            .values(status=wfs.INITIALIZING)
        )
        conn.execute(text(f"DELETE FROM {analytics_tracking}"))
        conn.execute(TaskExecution.__table__.delete())

    # Rerunning Init with version already matching must NOT drop, and MUST catch up
    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(
            reset_tables=False, catch_up=True, rebuild_if_outdated=True
        )

    assert not any(
        "Dropped view tables successfully" in r.message for r in caplog.records
    )

    with observer.connect() as conn:
        wf_row = conn.execute(
            WorkflowProgressView.__table__.select().where(
                WorkflowProgressView.workflow_id == wf_id
            )
        ).one()
        assert wf_row.status == wfs.DONE
        task_row = conn.execute(
            TaskExecution.__table__.select().where(TaskExecution.task_id == task_id)
        ).one()
        assert task_row.task_name == "cellpose"
        assert conn.execute(JobView.__table__.select()).all()
        assert conn.execute(JobProgressView.__table__.select()).all()

    # Check exact replayed counts in INFO logs
    messages = [r.message for r in caplog.records if r.levelno == logging.INFO]
    expected_wf_replayed = total_events - halfway_pos
    assert any(
        "WorkflowProgress" in msg and f"{expected_wf_replayed} event" in msg
        for msg in messages
    ), f"Expected WorkflowProgress to replay {expected_wf_replayed} events: {messages}"
    assert any(
        "WorkflowAnalytics" in msg and f"{total_events} event" in msg
        for msg in messages
    ), f"Expected WorkflowAnalytics to replay {total_events} events: {messages}"
    assert any(
        "JobAccounting" in msg and "0 event" in msg
        for msg in messages
    ), f"Expected JobAccounting to replay 0 events: {messages}"
    assert (
        client.wfProgress.recorder.max_tracking_id(WorkflowTracker.__name__)
        == total_events
    )
    assert (
        client.workflowAnalytics.recorder.max_tracking_id(WorkflowTracker.__name__)
        == total_events
    )


def test_default_normal_startup_does_not_drop_outdated_views(
    tracking_database, caplog
):
    make_client, _ = tracking_database
    client = make_client(True)
    _create_sample_workflow(client)
    assert client.get_stored_projection_version() is None

    caplog.clear()
    with caplog.at_level(logging.INFO):
        client.initialize_analytics_system(reset_tables=False)

    assert not any(
        "Dropped view tables successfully" in r.message for r in caplog.records
    )
    assert client.get_stored_projection_version() is None


def test_init_slurm_rebuilds_only_when_version_differs(
    tracking_database, caplog
):
    make_client, observer = tracking_database
    initial = make_client(True)
    _create_sample_workflow(initial)
    url = initial.sqlalchemy_url

    # First init_slurm=True sees missing projection version -> rebuilds & stores version
    caplog.clear()
    with caplog.at_level(logging.INFO):
        first_init = SlurmClient(
            host="localhost",
            init_slurm=True,
            track_workflows=True,
            enable_job_progress=True,
            enable_job_accounting=True,
            enable_workflow_analytics=True,
            sqlalchemy_url=url,
        )
    try:
        assert any(
            "Dropped view tables successfully" in r.message for r in caplog.records
        )
        assert (
            first_init.get_stored_projection_version()
            == ANALYTICS_PROJECTION_VERSION
        )
    finally:
        for name in (
            "workflowTracker",
            "jobAccounting",
            "jobProgress",
            "wfProgress",
            "workflowAnalytics",
        ):
            getattr(first_init, name).close()
        first_init.close()

    # Second init_slurm=True sees matching projection version -> does NOT drop
    caplog.clear()
    with caplog.at_level(logging.INFO):
        second_init = SlurmClient(
            host="localhost",
            init_slurm=True,
            track_workflows=True,
            enable_job_progress=True,
            enable_job_accounting=True,
            enable_workflow_analytics=True,
            sqlalchemy_url=url,
        )
    try:
        assert not any(
            "Dropped view tables successfully" in r.message for r in caplog.records
        )
        assert (
            second_init.get_stored_projection_version()
            == ANALYTICS_PROJECTION_VERSION
        )
    finally:
        for name in (
            "workflowTracker",
            "jobAccounting",
            "jobProgress",
            "wfProgress",
            "workflowAnalytics",
        ):
            getattr(second_init, name).close()
        second_init.close()


def test_missing_metadata_table_handled_gracefully(tracking_database):
    make_client, observer = tracking_database
    client = make_client(True)
    client.initialize_analytics_system(reset_tables=True)
    assert client.get_stored_projection_version() == ANALYTICS_PROJECTION_VERSION

    # Dropping the metadata table on a running stack is safe: treated as needing rebuild
    with observer.begin() as conn:
        conn.execute(
            text(f"DROP TABLE {AnalyticsProjectionMetadata.__tablename__}")
        )
    EngineManager.remove_session()

    assert client.get_stored_projection_version() is None
    assert client.needs_analytics_rebuild() is True
