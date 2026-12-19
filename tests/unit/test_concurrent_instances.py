"""Concurrent biomero instances on one event store (PostgreSQL only).

The instances share no aggregates, but every event takes the next position in
one global order and every instance projects the views into the same tables.
``tests/concurrency/concurrent_instances.py`` runs them as separate processes;
this checks that no command gives up and that every command that returned
stored its events exactly once, and that every view shows the final state of
every workflow once the instances are done.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "concurrency" / "concurrent_instances.py"
# Enough instances and events to make the saves race, small enough for CI.
PROCESSES = 6
WORKFLOWS_PER_PROCESS = 3
RUN_TIMEOUT_SECONDS = 900


@pytest.fixture
def concurrent_run():
    base_url = os.environ.get("BIOMERO_TEST_POSTGRES_URL")
    if not base_url:
        pytest.skip("BIOMERO_TEST_POSTGRES_URL not configured")
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "run", "--url", base_url,
         "--processes", str(PROCESSES), "--workflows", str(WORKFLOWS_PER_PROCESS)],
        capture_output=True, text=True, timeout=RUN_TIMEOUT_SECONDS, check=True)
    return json.loads(completed.stdout)


def test_concurrent_instances_store_every_event_exactly_once(concurrent_run):
    events = concurrent_run["events"]
    assert concurrent_run["hung_or_crashed"] == 0
    assert concurrent_run["gave_up_errors"] == {}
    assert events["workflows_completed"] == PROCESSES * WORKFLOWS_PER_PROCESS
    assert (events["missing"], events["doubled"], events["unexpected_topics"],
            events["stored_although_raised"]) == (0, 0, {}, 0)
    assert events["stored"] == events["expected"]
    assert events["notification_ids_unique"]


def test_concurrent_instances_leave_every_view_correct(concurrent_run):
    views = concurrent_run["views"]
    assert sorted(views) == ["job_accounting", "job_progress",
                             "task_execution", "workflow_progress"]
    assert {name: rows["correct"] for name, rows in views.items()} == {
        name: True for name in views}
