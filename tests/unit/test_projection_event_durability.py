"""Projection reads must not roll back the producer's shared event transaction."""

import logging
import os
import threading
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from biomero_schema.zarr import CanonicalInput, CanonicalZarrSource, PixelIdentity
from eventsourcing.persistence import IntegrityError as EventSourcingIntegrityError
from eventsourcing.persistence import Tracking
from fabric import Result
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError
from sqlalchemy.orm import Session

from biomero.constants import (IMAGE_IMPORT_SCRIPT, IMPORT_RESULTS_SCRIPT,
                               cancel_outcome,
                               LAUNCHER_MARKER, LEGACY_CLAIMED_STATUS,
                               PROGRESS_DONE, PROGRESS_RETRIEVING,
                               PROGRESS_RUNNING, RUN_WF_SCRIPT,
                               workflow_status as wfs)
from biomero.database import (EngineManager, JobProgressView, TaskExecution,
                              WorkflowProgressView)
from biomero.eventsourcing import WorkflowCancelled, WorkflowTracker
from biomero.views import (JobAccounting, JobProgress, WorkflowAnalytics,
                           WorkflowProgress, interpolate_task_progress)

# The user's workflow task and the Slurm job states it reports.
USER_TASK_NAME = 'cellpose'
JOB_STATE_RUNNING = 'RUNNING'
JOB_STATE_CANCELLED = 'CANCELLED'
JOB_STATE_COMPLETED = 'COMPLETED'


def events(observer, aggregate_id):
    def identity(value):
        if isinstance(value, (bytes, memoryview)):
            return bytes(value).hex()
        return str(value).replace('-', '')

    with observer.connect() as connection:
        return [(row.originator_version, row.topic.rsplit('.', 1)[-1])
                for row in connection.execute(text(
                    'SELECT originator_id, originator_version, topic '
                    'FROM workflowtracker_events ORDER BY originator_version'))
                if identity(row.originator_id) == aggregate_id.hex]


def workflow_status(observer, workflow_id):
    with observer.connect() as connection:
        return connection.execute(WorkflowProgressView.__table__.select().where(
            WorkflowProgressView.workflow_id == workflow_id)).one().status


@pytest.mark.parametrize('full', [False, True])
@pytest.mark.parametrize('terminal', ['failed', 'completed'])
def test_cold_client_terminal_event_survives_projection_rebuild(
        tracking_database, full, terminal):
    make_client, observer = tracking_database
    initial = make_client(full)
    workflow_id = initial.workflowTracker.initiate_workflow(
        'durability fixture', 'no HPC submission', 1, 1)
    task_id = initial.workflowTracker.add_task_to_workflow(
        workflow_id, RUN_WF_SCRIPT, 'test', [], {LAUNCHER_MARKER: 'test'})
    # A 2.9 beta stored its claim as a status; the current one is an event.
    initial.workflowTracker.update_task_status(task_id, LEGACY_CLAIMED_STATUS)
    assert initial.workflowTracker.claim_launcher_task(task_id, 'supervisor')
    before = events(observer, workflow_id)
    EngineManager.remove_session()
    cold = make_client(full)
    assert workflow_id not in cold.wfProgress.workflows
    if terminal == 'failed':
        cold.workflowTracker.fail_workflow(workflow_id, 'setup failed')
        expected_event, expected_status = 'WorkflowFailed', wfs.FAILED
    else:
        cold.workflowTracker.complete_workflow(workflow_id)
        expected_event, expected_status = 'WorkflowCompleted', wfs.DONE
    expected = before + [(before[-1][0] + 1, expected_event)]
    assert events(observer, workflow_id) == expected
    assert workflow_status(observer, workflow_id) == expected_status
    cold.initialize_analytics_system(reset_tables=True)
    assert events(observer, workflow_id) == expected
    assert workflow_status(observer, workflow_id) == expected_status
    assert cold.workflowTracker.find_launcher_task(workflow_id).id == task_id
    # The detached supervisor discovers candidates with this projection filter.
    with observer.connect() as connection:
        candidates = connection.execute(WorkflowProgressView.__table__.select().where(
            WorkflowProgressView.status.notin_(wfs.FINAL))).all()
    assert workflow_id not in [row.workflow_id for row in candidates]


@pytest.mark.parametrize('event_name, command, arguments', [
    ('TaskStarted', 'start_task', ()),
    ('TaskCompleted', 'complete_task', ('result retained',)),
    ('TaskFailed', 'fail_task', ('task failed',)),
])
def test_cold_analytics_lookup_preserves_task_event(
        tracking_database, event_name, command, arguments):
    make_client, observer = tracking_database
    initial = make_client()
    workflow_id = initial.workflowTracker.initiate_workflow('task fixture', '', 1, 1)
    task_id = initial.workflowTracker.add_task_to_workflow(workflow_id, 'analysis', 'test', [], {})
    before = events(observer, task_id)
    EngineManager.remove_session()
    cold = make_client()
    assert task_id not in cold.workflowAnalytics.tasks
    getattr(cold.workflowTracker, command)(task_id, *arguments)
    assert events(observer, task_id) == before + [(before[-1][0] + 1, event_name)]
    with observer.connect() as connection:
        projected = connection.execute(TaskExecution.__table__.select().where(
            TaskExecution.task_id == task_id)).one()
    assert projected.status == 'CREATED'
    if event_name in ('TaskCompleted', 'TaskFailed'):
        assert projected.end_time is not None
    if event_name == 'TaskFailed':
        assert projected.error_type == 'task failed'


# Database messages of a failed commit: a serialization failure, which
# ``retry_on_database_conflict`` retries, and a lost connection, which it
# raises at once.
CONFLICT_MESSAGE = 'could not serialize access due to concurrent update'
CONNECTION_LOST_MESSAGE = 'server closed the connection unexpectedly'


def stored_topics(observer):
    """The event names of every stored event, in the order they were stored."""
    with observer.connect() as connection:
        return [row.topic.rsplit('.', 1)[-1] for row in connection.execute(text(
            'SELECT topic FROM workflowtracker_events ORDER BY id'))]


def fail_first_commit(monkeypatch, message, armed=lambda: True):
    """Make the first armed commit of any session fail, as a database can.

    Patches the ``Session`` class, not the scoped session: ``write_view_row``
    commits the session it was handed, past the scoped registry.
    ``EngineManager.commit`` rolls the session back, discarding what was
    saved but not committed.

    Args:
        message (str): The database's message for the failed commit.
        armed (Callable): Whether a commit may fail now.

    Returns:
        dict: ``{'raised': n}``, the number of failures raised.
    """
    commit = Session.commit
    raised = {'raised': 0}

    def commit_or_fail(session):
        if raised['raised'] == 0 and armed():
            raised['raised'] += 1
            raise SQLAlchemyOperationalError('COMMIT', {}, Exception(message))
        return commit(session)

    monkeypatch.setattr(Session, 'commit', commit_or_fail)
    return raised


def canonical_input():
    """One canonical input of an image, as the export task records it."""
    identity = PixelIdentity(
        node_path='.', role='image', iscc_code='ISCC:KPIXEL',
        data_code='ISCC:GDATA', instance_code='ISCC:IINSTANCE',
        tool_version='0.1.0', imagewalk_revision='draft-2026-06',
        shape=(1, 1, 1, 16, 16), dtype='uint16',
        axes=('t', 'c', 'z', 'y', 'x'))
    source = CanonicalZarrSource(
        storage_root='group-1-data',
        relative_path='.processed/Image-3207.g1.ome.zarr', node_path='.',
        source_object_type='Image', source_object_id=3207,
        source_generation=1, interchange_profile='ngff-0.4-zarr-v2',
        pixel_identity=identity, pixel_identity_origin='raw',
        canonical_pixel_verified=True)
    return CanonicalInput(ordinal=0, selected_object_type='Image',
                          selected_object_id=3207, source=source)


def sbatch_result():
    """The Fabric result of an ``sbatch`` call, as the tracker stores it."""
    return Result(connection=None, command='sbatch job.sh', exited=0,
                  stdout='Submitted batch job 4242\n', stderr='')


# Every write command of the tracker that retries on a database conflict:
# how to call it on a workflow and its task, and the events it stores.
WRITE_COMMANDS = {
    'initiate_workflow': (
        lambda tracker, workflow_id, task_id:
            tracker.initiate_workflow('another', '', 1, 1),
        ['WorkflowInitiated']),
    'add_task_to_workflow': (
        lambda tracker, workflow_id, task_id: tracker.add_task_to_workflow(
            workflow_id, USER_TASK_NAME, 'test', [], {}),
        ['TaskCreated', 'TaskAdded']),
    'record_canonical_inputs': (
        lambda tracker, workflow_id, task_id: tracker.record_canonical_inputs(
            workflow_id, task_id, [canonical_input()]),
        ['CanonicalInputsRecorded']),
    'start_workflow': (
        lambda tracker, workflow_id, task_id:
            tracker.start_workflow(workflow_id),
        ['WorkflowStarted']),
    'complete_workflow': (
        lambda tracker, workflow_id, task_id:
            tracker.complete_workflow(workflow_id),
        ['WorkflowCompleted']),
    'fail_workflow': (
        lambda tracker, workflow_id, task_id:
            tracker.fail_workflow(workflow_id, 'workflow failed'),
        ['WorkflowFailed']),
    'request_workflow_cancel': (
        lambda tracker, workflow_id, task_id:
            tracker.request_workflow_cancel(workflow_id, 'user asked'),
        ['CancelRequested']),
    'request_workflow_cancel_for_user': (
        lambda tracker, workflow_id, task_id:
            tracker.request_workflow_cancel_for_user(
                workflow_id, 1, may_cancel_others=False,
                reason='user asked'),
        ['CancelRequested']),
    'start_task': (
        lambda tracker, workflow_id, task_id: tracker.start_task(task_id),
        ['TaskStarted']),
    'complete_task': (
        lambda tracker, workflow_id, task_id:
            tracker.complete_task(task_id, 'done'),
        ['TaskCompleted']),
    'fail_task': (
        lambda tracker, workflow_id, task_id:
            tracker.fail_task(task_id, 'task failed'),
        ['TaskFailed']),
    'add_job_id': (
        lambda tracker, workflow_id, task_id: tracker.add_job_id(task_id, 4242),
        ['JobIdAdded']),
    'add_result': (
        lambda tracker, workflow_id, task_id:
            tracker.add_result(task_id, sbatch_result()),
        ['ResultAdded']),
    'update_task_status': (
        lambda tracker, workflow_id, task_id:
            tracker.update_task_status(task_id, JOB_STATE_RUNNING),
        ['StatusUpdated']),
    'update_task_progress': (
        lambda tracker, workflow_id, task_id:
            tracker.update_task_progress(task_id, '40%'),
        ['ProgressUpdated']),
    'record_storage_provenance': (
        lambda tracker, workflow_id, task_id:
            tracker.record_storage_provenance(task_id, 'target', {'size': 1}),
        ['StorageProvenanceRecorded']),
}


def tracker_with_task(make_client):
    """A tracker with all views, a workflow and its user task."""
    tracker = make_client(full=True).workflowTracker
    workflow_id = tracker.initiate_workflow('failed commit', '', 1, 1)
    task_id = tracker.add_task_to_workflow(
        workflow_id, USER_TASK_NAME, 'test', [], {})
    return tracker, workflow_id, task_id


@pytest.mark.parametrize('command', sorted(WRITE_COMMANDS))
def test_command_redoes_a_conflicting_event_commit_and_stores_it_once(
        tracking_database, monkeypatch, command):
    make_client, observer = tracking_database
    tracker, workflow_id, task_id = tracker_with_task(make_client)
    write, expected_events = WRITE_COMMANDS[command]
    stored_before = stored_topics(observer)

    raised = fail_first_commit(monkeypatch, CONFLICT_MESSAGE)
    write(tracker, workflow_id, task_id)

    assert raised == {'raised': 1}
    assert stored_topics(observer) == stored_before + expected_events


@pytest.mark.parametrize('command', sorted(WRITE_COMMANDS))
def test_command_raises_a_lost_connection_at_the_event_commit_and_stores_nothing(
        tracking_database, monkeypatch, command):
    make_client, observer = tracking_database
    tracker, workflow_id, task_id = tracker_with_task(make_client)
    write, _ = WRITE_COMMANDS[command]
    stored_before = stored_topics(observer)

    raised = fail_first_commit(monkeypatch, CONNECTION_LOST_MESSAGE)
    with pytest.raises(SQLAlchemyOperationalError, match=CONNECTION_LOST_MESSAGE):
        write(tracker, workflow_id, task_id)

    assert raised == {'raised': 1}
    assert stored_topics(observer) == stored_before


@pytest.mark.parametrize('command', sorted(WRITE_COMMANDS))
def test_failed_commit_of_view_updates_is_a_warning_not_a_second_event(
        tracking_database, monkeypatch, caplog, command):
    """The command's commit after ``save()`` holds only what the views left."""
    make_client, observer = tracking_database
    tracker, workflow_id, task_id = tracker_with_task(make_client)
    write, expected_events = WRITE_COMMANDS[command]
    stored_before = stored_topics(observer)
    committing_view_updates = {'now': False}
    commit_view_updates = WorkflowTracker._commit_view_updates

    def commit_view_updates_and_note():
        committing_view_updates['now'] = True
        try:
            commit_view_updates()
        finally:
            committing_view_updates['now'] = False

    monkeypatch.setattr(WorkflowTracker, '_commit_view_updates',
                        staticmethod(commit_view_updates_and_note))
    raised = fail_first_commit(monkeypatch, CONFLICT_MESSAGE,
                               armed=lambda: committing_view_updates['now'])
    with caplog.at_level(logging.WARNING, logger='biomero.eventsourcing'):
        write(tracker, workflow_id, task_id)

    assert raised == {'raised': 1}
    assert stored_topics(observer) == stored_before + expected_events
    assert [(record.levelname, record.getMessage()) for record in caplog.records
            if record.name == 'biomero.eventsourcing'] == [(
                'WARNING', '[WFT] Could not commit the view updates after the '
                'event was stored; the views miss them until they are rebuilt')]


def launcher_task(tracker):
    """A workflow queued for a detached supervisor: its launcher task."""
    workflow_id = tracker.initiate_workflow('detached run', '', 1, 1)
    return tracker.add_task_to_workflow(
        workflow_id, RUN_WF_SCRIPT, 'test', [], {LAUNCHER_MARKER: 'test'})


@pytest.mark.parametrize('message', [CONFLICT_MESSAGE, CONNECTION_LOST_MESSAGE])
def test_failed_claim_commit_is_raised_not_reported_as_claimed(
        tracking_database, monkeypatch, message):
    make_client, observer = tracking_database
    tracker = make_client(full=True).workflowTracker
    task_id = launcher_task(tracker)

    fail_first_commit(monkeypatch, message)
    with pytest.raises(SQLAlchemyOperationalError, match=message):
        tracker.claim_launcher_task(task_id, 'supervisor')

    assert 'LauncherClaimed' not in stored_topics(observer)
    assert tracker.repository.get(task_id).claimed_by is None
    # The session was rolled back, so the next claim goes through.
    assert tracker.claim_launcher_task(task_id, 'supervisor')
    assert stored_topics(observer).count('LauncherClaimed') == 1


@pytest.mark.parametrize('message', [CONFLICT_MESSAGE, CONNECTION_LOST_MESSAGE])
def test_failed_release_commit_is_raised_not_reported_as_released(
        tracking_database, monkeypatch, message):
    make_client, observer = tracking_database
    tracker = make_client(full=True).workflowTracker
    task_id = launcher_task(tracker)
    assert tracker.claim_launcher_task(task_id, 'supervisor')

    fail_first_commit(monkeypatch, message)
    with pytest.raises(SQLAlchemyOperationalError, match=message):
        tracker.release_launcher_task(task_id, 'supervisor')

    assert 'LauncherReleased' not in stored_topics(observer)
    assert tracker.repository.get(task_id).claimed_by == 'supervisor'
    # The session was rolled back, so the next release goes through.
    assert tracker.release_launcher_task(task_id, 'supervisor')
    assert stored_topics(observer).count('LauncherReleased') == 1


# How long the second session may take to queue behind the first one's lock.
LOCK_WAIT_TIMEOUT_SECONDS = 30


def hold_uncommitted(tracker, aggregate):
    """Store an aggregate's pending events in this thread's session, without
    committing them, as a concurrent instance does in the middle of its save.

    The event store locks its table on PostgreSQL until the commit.
    """
    tracker.events.put(aggregate.collect_events())


def start_in_second_session(command):
    """Run a command in a thread, so in a session (and connection) of its own.

    Returns:
        tuple: The thread and a dict that receives its ``result`` or ``error``.
    """
    outcome = {}

    def run():
        try:
            outcome['result'] = command()
        except Exception as error:  # reported by the test's assertions
            outcome['error'] = error
        finally:
            EngineManager.remove_session()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def wait_until_blocked_on_a_lock(observer, thread):
    """Whether the thread's session queues for a lock before the timeout."""
    deadline = time.monotonic() + LOCK_WAIT_TIMEOUT_SECONDS
    while thread.is_alive() and time.monotonic() < deadline:
        with observer.connect() as connection:
            waiting = connection.execute(text(
                'SELECT count(*) FROM pg_locks WHERE NOT granted')).scalar()
        if waiting:
            return True
        time.sleep(0.1)
    return False


def finish_after_first_commit(observer, thread):
    """Check the second session waits for the first, then let it finish."""
    blocked = wait_until_blocked_on_a_lock(observer, thread)
    EngineManager.commit()
    thread.join(LOCK_WAIT_TIMEOUT_SECONDS)
    assert blocked
    assert not thread.is_alive()


def require_postgres(observer):
    if observer.dialect.name != 'postgresql':
        pytest.skip('two sessions only race on a database server')


def notification_ids(observer, topic):
    """The positions of an event in the global order, by event name."""
    with observer.connect() as connection:
        return [row.id for row in connection.execute(text(
            'SELECT id, topic FROM workflowtracker_events ORDER BY id'))
            if row.topic.endswith('.' + topic)]


def test_instance_saving_another_workflow_waits_for_its_place_in_the_order(
        tracking_database):
    """Instances share no workflows, only the one global event order."""
    make_client, observer = tracking_database
    require_postgres(observer)
    tracker, _, task_id = tracker_with_task(make_client)
    other_workflow_id = tracker.initiate_workflow('other workflow', '', 1, 1)
    other_task_id = tracker.add_task_to_workflow(
        other_workflow_id, USER_TASK_NAME, 'test', [], {})
    task = tracker.repository.get(task_id)
    task.update_task_status(JOB_STATE_RUNNING)
    hold_uncommitted(tracker, task)

    thread, outcome = start_in_second_session(
        lambda: tracker.update_task_progress(other_task_id, '40%'))
    finish_after_first_commit(observer, thread)

    assert 'error' not in outcome
    assert [topic for _, topic in events(observer, other_task_id)].count(
        'ProgressUpdated') == 1
    # Positions follow the commits: the held event first, then the waiter's.
    assert notification_ids(observer, 'StatusUpdated')[-1] < \
        notification_ids(observer, 'ProgressUpdated')[-1]


def test_concurrent_claim_loses_to_the_held_claim(tracking_database):
    make_client, observer = tracking_database
    require_postgres(observer)
    tracker = make_client(full=True).workflowTracker
    task_id = launcher_task(tracker)
    task = tracker.repository.get(task_id)
    task.claim_launcher('supervisor-1', datetime.now(timezone.utc))
    hold_uncommitted(tracker, task)

    thread, outcome = start_in_second_session(
        lambda: tracker.claim_launcher_task(task_id, 'supervisor-2'))
    finish_after_first_commit(observer, thread)

    assert outcome == {'result': False}
    assert stored_topics(observer).count('LauncherClaimed') == 1
    assert tracker.repository.get(task_id).claimed_by == 'supervisor-1'


PROJECTIONS = (JobAccounting, JobProgress, WorkflowProgress, WorkflowAnalytics)


def runner_projection(client, projection_cls):
    """The projection that the client's runner notifies on each save.

    The client's own listener attributes are copies (fabric keeps unknown
    attributes in its config), so patch the runner's instance.
    """
    return client.workflowTracker.followers[0].get(projection_cls)


def let_other_process_project_first(monkeypatch, producer, other_process,
                                    event_name=None):
    """Let another process project the producer's new events first.

    Each projection of the other process (sharing the tracking rows) handles
    the new events after the producer's projection has selected them, but
    before it has recorded them.

    Args:
        event_name: Only race for notifications of this event, if given.
    """
    def patch(projection_cls):
        mine = runner_projection(producer, projection_cls)
        theirs = runner_projection(other_process, projection_cls)
        convert = mine.convert_notifications

        def convert_after_other_process(leader_name, notifications):
            if event_name is None or any(
                    notification.topic.endswith('.' + event_name)
                    for notification in notifications):
                theirs.pull_and_process(leader_name=leader_name)
            return convert(leader_name, notifications)

        monkeypatch.setattr(mine, 'convert_notifications',
                            convert_after_other_process)

    for projection_cls in PROJECTIONS:
        patch(projection_cls)


def test_events_projected_by_another_process_do_not_fail_the_save(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    producer = make_client()
    other_process = make_client()
    workflow_id = producer.workflowTracker.initiate_workflow('two runners', '', 1, 1)

    let_other_process_project_first(monkeypatch, producer, other_process)
    task_id = producer.workflowTracker.add_task_to_workflow(
        workflow_id, RUN_WF_SCRIPT, 'test', [], {})

    assert producer.workflowTracker.repository.get(workflow_id).tasks == [task_id]
    assert (1, 'TaskAdded') in events(observer, workflow_id)


def test_skipped_task_added_does_not_drop_later_task_events(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    producer = make_client()
    other_process = make_client()
    workflow_id = producer.workflowTracker.initiate_workflow('skipped', '', 1, 1)
    # The producer projects TaskCreated itself; the other process TaskAdded.
    with monkeypatch.context() as race:
        let_other_process_project_first(race, producer, other_process,
                                        event_name='TaskAdded')
        task_id = producer.workflowTracker.add_task_to_workflow(
            workflow_id, IMPORT_RESULTS_SCRIPT, 'test', [], {})

    producer.workflowTracker.update_task_status(task_id, wfs.IMPORTED)

    with observer.connect() as connection:
        row = connection.execute(WorkflowProgressView.__table__.select().where(
            WorkflowProgressView.workflow_id == workflow_id)).one()
        task_row = connection.execute(TaskExecution.__table__.select().where(
            TaskExecution.task_id == task_id)).one()
    assert (row.status, row.progress) == (wfs.IMPORTED, PROGRESS_RETRIEVING)
    assert (task_row.user_id, task_row.group_id) == (1, 1)


SLURM_JOB_ID = 4711


def two_instances_with_a_running_job(make_client):
    """Instance A with a running user task and its job, and a second instance.

    Returns:
        tuple: The two clients, the workflow id and the task id.
    """
    first, second = make_client(), make_client()
    tracker = first.workflowTracker
    workflow_id = tracker.initiate_workflow('two instances', '', 1, 1)
    task_id = tracker.add_task_to_workflow(
        workflow_id, USER_TASK_NAME, 'test', [], {})
    tracker.start_task(task_id)
    tracker.add_job_id(task_id, SLURM_JOB_ID)
    tracker.update_task_status(task_id, JOB_STATE_RUNNING)
    return first, second, workflow_id, task_id


def pull_all_views(client):
    """Let each view of the client project what is stored and not yet projected."""
    for projection_cls in PROJECTIONS:
        runner_projection(client, projection_cls).pull_and_process(
            leader_name=WorkflowTracker.__name__)


def job_row(observer):
    """Status and progress of the test job's progress view row."""
    with observer.connect() as connection:
        row = connection.execute(JobProgressView.__table__.select().where(
            JobProgressView.slurm_job_id == SLURM_JOB_ID)).one()
    return row.status, row.progress


def test_each_event_is_committed_once_with_its_position(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    client = make_client(full=False)
    projection = runner_projection(client, WorkflowProgress)
    EngineManager.remove_session()
    web = bare_tracker()
    try:
        workflow_id = web.initiate_workflow('committed once', '', 1, 1)
        web.add_task_to_workflow(workflow_id, USER_TASK_NAME, 'test', [], {})
    finally:
        web.close()
        web.factory.datastore.engine.dispose()
    commit = Session.commit
    commits = []
    monkeypatch.setattr(Session, 'commit',
                        lambda session: (commits.append(1), commit(session))[1])

    projection.pull_and_process(leader_name=WorkflowTracker.__name__)

    stored_events = 3  # WorkflowInitiated, TaskCreated, TaskAdded
    assert len(commits) == stored_events
    assert projection.recorder.max_tracking_id(WorkflowTracker.__name__) == \
        notification_ids(observer, 'TaskAdded')[-1]


def test_failing_handler_leaves_no_pending_row_or_lock(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    first, _, _, task_id = two_instances_with_a_running_job(make_client)
    projection = runner_projection(first, JobProgress)
    handle = projection.policy

    def write_then_fail(domain_event, processing_event):
        handle(domain_event, processing_event)
        raise RuntimeError('handler failed')

    monkeypatch.setattr(projection, 'policy', write_then_fail)
    with pytest.raises(RuntimeError):
        first.workflowTracker.update_task_progress(task_id, '50%')

    assert not EngineManager.get_session().in_transaction()
    assert projection.cached_position is None
    assert job_row(observer) == (JOB_STATE_RUNNING, None)


def test_lagging_instance_does_not_write_an_older_row(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    first, second, _, task_id = two_instances_with_a_running_job(make_client)
    EngineManager.remove_session()
    web = bare_tracker()
    try:
        web.update_task_progress(task_id, '50%')
        web.update_task_status(task_id, JOB_STATE_COMPLETED)
    finally:
        web.close()
        web.factory.datastore.engine.dispose()

    # The second instance projects both events after the first has checked its
    # position for the first of them, but before it has handled it.
    mine = runner_projection(first, JobProgress)
    theirs = runner_projection(second, JobProgress)
    handle = mine.policy

    def policy_after_other_instance(domain_event, processing_event):
        theirs.pull_and_process(leader_name=WorkflowTracker.__name__)
        handle(domain_event, processing_event)

    monkeypatch.setattr(mine, 'policy', policy_after_other_instance)
    mine.pull_and_process(leader_name=WorkflowTracker.__name__)

    assert job_row(observer) == (JOB_STATE_COMPLETED, '50%')


def test_instance_with_an_outdated_cache_keeps_what_others_projected(
        tracking_database):
    make_client, observer = tracking_database
    first, second, workflow_id, task_id = two_instances_with_a_running_job(
        make_client)
    EngineManager.remove_session()
    web = bare_tracker()
    try:
        web.update_task_status(task_id, JOB_STATE_COMPLETED)
        pull_all_views(second)
        web.update_task_progress(task_id, '75%')
        web.complete_task(task_id, 'done')
    finally:
        web.close()
        web.factory.datastore.engine.dispose()

    # The first instance still caches the task as running.
    pull_all_views(first)

    assert job_row(observer) == (JOB_STATE_COMPLETED, '75%')
    assert workflow_row(observer, workflow_id)[0] == (
        wfs.JOB_STATUS + JOB_STATE_COMPLETED)
    with observer.connect() as connection:
        task_row = connection.execute(TaskExecution.__table__.select().where(
            TaskExecution.task_id == task_id)).one()
    assert (task_row.status, task_row.end_time is not None) == (
        JOB_STATE_COMPLETED, True)


def test_progress_survives_another_instance_projecting_in_between(
        tracking_database):
    make_client, observer = tracking_database
    first, second, workflow_id, task_id = two_instances_with_a_running_job(
        make_client)
    first.workflowTracker.update_task_progress(task_id, '43%')
    EngineManager.remove_session()
    web = bare_tracker()
    try:
        web.add_job_id(task_id, SLURM_JOB_ID + 1)
    finally:
        web.close()
        web.factory.datastore.engine.dispose()
    pull_all_views(second)

    # The first instance drops its cache, so the 43% is looked up again.
    first.workflowTracker.update_task_status(task_id, JOB_STATE_COMPLETED)

    assert workflow_row(observer, workflow_id) == (
        wfs.JOB_STATUS + JOB_STATE_COMPLETED, interpolate_task_progress('43%'))


def test_second_instance_waits_for_the_first_to_finish_an_event(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    require_postgres(observer)
    first, second, _, task_id = two_instances_with_a_running_job(make_client)
    EngineManager.remove_session()
    web = bare_tracker()
    try:
        web.update_task_progress(task_id, '50%')
    finally:
        web.close()
        web.factory.datastore.engine.dispose()
    mine = runner_projection(first, JobProgress)
    theirs = runner_projection(second, JobProgress)
    handle = mine.policy
    holding, released = threading.Event(), threading.Event()

    def policy_held(domain_event, processing_event):
        holding.set()
        assert released.wait(LOCK_WAIT_TIMEOUT_SECONDS)
        handle(domain_event, processing_event)

    monkeypatch.setattr(mine, 'policy', policy_held)
    other_policy = MagicMock()
    monkeypatch.setattr(theirs, 'policy', other_policy)
    leader_name = WorkflowTracker.__name__
    holder, holder_outcome = start_in_second_session(
        lambda: mine.pull_and_process(leader_name=leader_name))
    assert holding.wait(LOCK_WAIT_TIMEOUT_SECONDS)
    waiter, waiter_outcome = start_in_second_session(
        lambda: theirs.pull_and_process(leader_name=leader_name))
    blocked = wait_until_blocked_on_a_lock(observer, waiter)
    released.set()
    holder.join(LOCK_WAIT_TIMEOUT_SECONDS)
    waiter.join(LOCK_WAIT_TIMEOUT_SECONDS)

    assert blocked
    assert (holder_outcome, waiter_outcome) == ({'result': None},
                                                {'result': None})
    other_policy.assert_not_called()
    assert job_row(observer) == (JOB_STATE_RUNNING, '50%')


def test_stale_status_does_not_overwrite_a_finished_workflow(tracking_database):
    make_client, observer = tracking_database
    initial = make_client()
    tracker = initial.workflowTracker
    workflow_id = tracker.initiate_workflow('stale status', '', 1, 1)
    task_id = tracker.add_task_to_workflow(
        workflow_id, IMPORT_RESULTS_SCRIPT, 'test', [], {})
    tracker.update_task_status(task_id, wfs.IMPORTED)
    stale_notification = tracker.notification_log.select(
        start=1, limit=10)[-1]
    tracker.complete_workflow(workflow_id)
    assert workflow_status(observer, workflow_id) == wfs.DONE
    EngineManager.remove_session()

    cold = make_client(full=False)
    leader_name = WorkflowTracker.__name__
    stale_event = cold.workflowTracker.mapper.to_domain_event(stale_notification)
    fresh_id = cold.wfProgress.recorder.max_tracking_id(leader_name) + 1
    cold.wfProgress.process_event(stale_event, Tracking(
        application_name=leader_name, notification_id=fresh_id))

    with observer.connect() as connection:
        row = connection.execute(WorkflowProgressView.__table__.select().where(
            WorkflowProgressView.workflow_id == workflow_id)).one()
    assert (row.status, row.progress) == (wfs.DONE, PROGRESS_DONE)
    assert cold.wfProgress.workflows[workflow_id]['status'] == wfs.DONE


def workflow_row(observer, workflow_id):
    """Status and progress of a workflow's progress view row."""
    with observer.connect() as connection:
        row = connection.execute(WorkflowProgressView.__table__.select().where(
            WorkflowProgressView.workflow_id == workflow_id)).one()
    return row.status, row.progress


def start_user_task(tracker, workflow_id):
    """Add and start the user's workflow task; it reports JOB_RUNNING."""
    task_id = tracker.add_task_to_workflow(
        workflow_id, USER_TASK_NAME, 'test', [], {})
    tracker.start_task(task_id)
    tracker.update_task_status(task_id, JOB_STATE_RUNNING)
    return task_id


def candidate_workflow_ids(observer):
    """Workflows the detached supervisor would consider: not final."""
    with observer.connect() as connection:
        return [row.workflow_id for row in connection.execute(
            WorkflowProgressView.__table__.select().where(
                WorkflowProgressView.status.notin_(wfs.FINAL))).all()]


def test_cancelled_run_shows_cancelling_then_cancelled(tracking_database):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('cancelled run', '', 1, 1)
    task_id = start_user_task(tracker, workflow_id)
    assert workflow_status(observer, workflow_id) == \
        wfs.JOB_STATUS + JOB_STATE_RUNNING

    tracker.request_workflow_cancel(workflow_id, 'Cancelled by alice')
    assert workflow_row(observer, workflow_id) == (wfs.CANCELLING,
                                                   PROGRESS_RUNNING)
    assert workflow_id in candidate_workflow_ids(observer)
    # What the run reports while it stops changes neither status nor
    # progress, not even a task that implies a later phase.
    tracker.update_task_status(task_id, JOB_STATE_CANCELLED)
    tracker.fail_task(task_id, 'Cancelled by alice')
    retrieve_task_id = tracker.add_task_to_workflow(
        workflow_id, IMAGE_IMPORT_SCRIPT, 'test', [], {})
    tracker.start_task(retrieve_task_id)
    assert workflow_row(observer, workflow_id) == (wfs.CANCELLING,
                                                   PROGRESS_RUNNING)

    tracker.fail_workflow(workflow_id, 'Cancelled by alice')
    assert workflow_row(observer, workflow_id) == (wfs.CANCELLED,
                                                   PROGRESS_RUNNING)
    assert workflow_id not in candidate_workflow_ids(observer)

    client.initialize_analytics_system(reset_tables=True)
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED


def start_import_task(tracker, workflow_id, script, importing):
    """Complete the analysis task and start the import task after it."""
    job_task_id = start_user_task(tracker, workflow_id)
    tracker.update_task_status(job_task_id, JOB_STATE_COMPLETED)
    tracker.complete_task(job_task_id, 'Job 1 is COMPLETED.')
    import_task_id = tracker.add_task_to_workflow(
        workflow_id, script, 'test', [], {})
    tracker.start_task(import_task_id)
    if importing:
        tracker.update_task_status(import_task_id, wfs.IMPORTING)
    return import_task_id


@pytest.mark.parametrize('importing', [True, False])
@pytest.mark.parametrize('script', [IMPORT_RESULTS_SCRIPT, IMAGE_IMPORT_SCRIPT])
def test_cancel_during_the_import_ends_cancelled(
        tracking_database, script, importing):
    make_client, observer = tracking_database
    tracker = make_client().workflowTracker
    workflow_id = tracker.initiate_workflow('cancelled import', '', 1, 1)
    import_task_id = start_import_task(tracker, workflow_id, script, importing)
    tracker.request_workflow_cancel(workflow_id, 'Cancelled by alice')

    # What cancel_workflow_run records: the task is closed, then the run fails.
    tracker.update_task_status(import_task_id, wfs.CANCELLED)
    assert workflow_status(observer, workflow_id) == wfs.CANCELLING
    tracker.fail_task(import_task_id, 'Cancelled by alice')
    tracker.fail_workflow(workflow_id, 'Cancelled by alice')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED


def test_import_that_fails_on_its_own_ends_failed_with_the_run(
        tracking_database):
    make_client, observer = tracking_database
    tracker = make_client().workflowTracker
    workflow_id = tracker.initiate_workflow('failed import', '', 1, 1)
    import_task_id = start_import_task(
        tracker, workflow_id, IMPORT_RESULTS_SCRIPT, True)

    tracker.update_task_status(import_task_id, wfs.FAILED)
    tracker.fail_task(import_task_id, 'No images')
    assert workflow_status(observer, workflow_id) == wfs.IMPORTING
    tracker.fail_workflow(workflow_id, 'No images')
    assert workflow_status(observer, workflow_id) == wfs.FAILED


def test_cancel_request_and_end_projected_by_two_instances(
        tracking_database):
    """The instance that ends the run is not the one that saw the cancel."""
    make_client, observer = tracking_database
    requesting = make_client().workflowTracker
    ending = make_client().workflowTracker
    workflow_id = requesting.initiate_workflow('two instances', '', 1, 1)
    import_task_id = start_import_task(
        requesting, workflow_id, IMPORT_RESULTS_SCRIPT, True)
    requesting.request_workflow_cancel(workflow_id, 'Cancelled by alice')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLING

    ending.update_task_status(import_task_id, wfs.CANCELLED)
    ending.fail_task(import_task_id, 'Cancelled by alice')
    ending.fail_workflow(workflow_id, 'Cancelled by alice')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED


@pytest.mark.parametrize('end, expected_status', [
    ('complete_workflow', wfs.DONE),
    ('fail_workflow', wfs.FAILED),
])
def test_cancel_request_after_the_end_keeps_the_final_status(
        tracking_database, end, expected_status):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('ended run', '', 1, 1)
    start_user_task(tracker, workflow_id)
    end_arguments = ('job failed',) if end == 'fail_workflow' else ()
    getattr(tracker, end)(workflow_id, *end_arguments)

    tracker.request_workflow_cancel(workflow_id, 'too late')

    assert workflow_status(observer, workflow_id) == expected_status
    client.initialize_analytics_system(reset_tables=True)
    assert workflow_status(observer, workflow_id) == expected_status


def test_run_that_completes_despite_a_cancel_request_is_done(
        tracking_database):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('completed anyway', '', 1, 1)
    start_user_task(tracker, workflow_id)
    tracker.request_workflow_cancel(workflow_id, 'Cancelled by alice')

    tracker.complete_workflow(workflow_id)

    assert workflow_status(observer, workflow_id) == wfs.DONE


def test_restarted_process_keeps_showing_the_cancel(tracking_database):
    make_client, observer = tracking_database
    initial = make_client()
    workflow_id = initial.workflowTracker.initiate_workflow(
        'cancel across restart', '', 1, 1)
    task_id = start_user_task(initial.workflowTracker, workflow_id)
    initial.workflowTracker.request_workflow_cancel(workflow_id, 'by alice')
    EngineManager.remove_session()

    cold = make_client()
    assert workflow_id not in cold.wfProgress.workflows
    cold.workflowTracker.update_task_status(task_id, JOB_STATE_CANCELLED)
    assert workflow_status(observer, workflow_id) == wfs.CANCELLING
    cold.workflowTracker.fail_workflow(workflow_id, 'by alice')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED


def test_process_that_missed_the_cancel_request_keeps_it(tracking_database):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('missed cancel', '', 1, 1)
    task_id = start_user_task(tracker, workflow_id)
    tracker.request_workflow_cancel(workflow_id, 'by alice')
    # Another process projected the cancel request; this one's cached state
    # still shows the run's phase.
    cached = runner_projection(client, WorkflowProgress).workflows[workflow_id]
    stale_status = wfs.JOB_STATUS + JOB_STATE_RUNNING
    cached['status'] = stale_status

    tracker.update_task_status(task_id, JOB_STATE_CANCELLED)
    assert workflow_status(observer, workflow_id) == wfs.CANCELLING
    assert cached['status'] == wfs.CANCELLING

    cached['status'] = stale_status
    tracker.fail_workflow(workflow_id, 'by alice')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED
    assert cached['status'] == wfs.CANCELLED


def bare_tracker():
    """A tracker as a web frontend or a script opens it.

    No ``SlurmClient``, so no SSH and no views; its own engine instead of the
    shared scoped session; and it creates no tables.
    """
    return WorkflowTracker(env={
        'PERSISTENCE_MODULE': 'eventsourcing_sqlalchemy',
        'SQLALCHEMY_URL': os.environ['SQLALCHEMY_URL'],
        'SQLALCHEMY_SCOPED_SESSION_TOPIC': '',
        'CREATE_TABLE': 'no', 'WORKFLOWTRACKER_CREATE_TABLE': 'no',
    })


def test_cancel_from_a_bare_tracker_is_projected_by_a_full_instance(
        tracking_database):
    make_client, observer = tracking_database
    initial = make_client()
    workflow_id = initial.workflowTracker.initiate_workflow(
        'cancel from web', '', 1, 1)
    task_id = start_user_task(initial.workflowTracker, workflow_id)
    EngineManager.remove_session()

    web = bare_tracker()
    try:
        outcome = web.request_workflow_cancel_for_user(
            workflow_id, 1, may_cancel_others=False,
            reason='Wrong channel selected')
    finally:
        web.close()
        web.factory.datastore.engine.dispose()

    assert outcome == cancel_outcome.REQUESTED
    # Without views the bare tracker only stored the event.
    assert workflow_status(observer, workflow_id) == \
        wfs.JOB_STATUS + JOB_STATE_RUNNING
    executor = make_client()
    with pytest.raises(WorkflowCancelled, match='Wrong channel selected'):
        executor.workflowTracker.raise_if_cancel_requested(workflow_id)
    # The full instance's next save projects the stored request.
    executor.workflowTracker.update_task_status(task_id, JOB_STATE_CANCELLED)
    assert workflow_row(observer, workflow_id) == (wfs.CANCELLING,
                                                   PROGRESS_RUNNING)
    executor.workflowTracker.fail_workflow(workflow_id, 'Wrong channel selected')
    assert workflow_status(observer, workflow_id) == wfs.CANCELLED
    assert executor.workflowTracker.repository.get(
        workflow_id).cancel_requested_by == 1


def test_tracking_conflict_without_recorded_position_still_raises(
        tracking_database, monkeypatch):
    make_client, _ = tracking_database
    client = make_client(full=False)
    tracker = client.workflowTracker
    tracker.initiate_workflow('genuine conflict', '', 1, 1)
    notification = tracker.notification_log.select(start=1, limit=1)[0]
    domain_event = tracker.mapper.to_domain_event(notification)
    projection = client.wfProgress

    def conflicting_record(processing_event):
        raise EventSourcingIntegrityError()

    monkeypatch.setattr(projection, '_record', conflicting_record)
    monkeypatch.setattr(projection.recorder, 'has_tracking_id',
                        lambda *args: False)
    with pytest.raises(EventSourcingIntegrityError):
        projection.process_event(domain_event, Tracking(
            application_name=WorkflowTracker.__name__,
            notification_id=notification.id + 100))


def test_database_tracking_conflict_is_raised_after_the_rollback(
        tracking_database, monkeypatch):
    make_client, _ = tracking_database
    client = make_client(full=False)
    tracker = client.workflowTracker
    tracker.initiate_workflow('database conflict', '', 1, 1)
    notification = tracker.notification_log.select(start=1, limit=1)[0]
    domain_event = tracker.mapper.to_domain_event(notification)
    projection = client.wfProgress

    # Two processes inserting a projection's first tracking row: the
    # database refuses one, and its transaction is aborted.
    def database_conflict(processing_event):
        try:
            raise SQLAlchemyIntegrityError(
                'INSERT', {}, Exception('duplicate key value violates unique '
                                        'constraint "workflowprogress_tracking_pkey"'))
        except SQLAlchemyIntegrityError as error:
            raise EventSourcingIntegrityError(error) from error

    # Recorded by the other process by the time the database refuses this one:
    # with a cause, it is raised nevertheless (and not skipped).
    monkeypatch.setattr(projection, '_record', database_conflict)
    monkeypatch.setattr(projection.recorder, 'has_tracking_id',
                        lambda *args: True)
    rollback = MagicMock()
    monkeypatch.setattr(EngineManager, 'rollback', rollback)
    with pytest.raises(EventSourcingIntegrityError):
        projection.process_event(domain_event, Tracking(
            application_name=WorkflowTracker.__name__,
            notification_id=notification.id + 100))

    # The event's view write was rolled back with it.
    rollback.assert_called_once()


def test_tracking_conflict_after_another_process_recorded_is_skipped(
        tracking_database, monkeypatch, caplog):
    make_client, _ = tracking_database
    client = make_client(full=False)
    tracker = client.workflowTracker
    tracker.initiate_workflow('racing conflict', '', 1, 1)
    notification = tracker.notification_log.select(start=1, limit=1)[0]
    domain_event = tracker.mapper.to_domain_event(notification)
    projection = client.wfProgress

    def conflicting_record(processing_event):
        raise EventSourcingIntegrityError()

    # Recorded by the other process by the time it conflicts.
    recorded = iter([True])
    monkeypatch.setattr(projection, '_record', conflicting_record)
    monkeypatch.setattr(projection.recorder, 'has_tracking_id',
                        lambda *args: next(recorded))
    with caplog.at_level(logging.DEBUG, logger='biomero.views'):
        projection.process_event(domain_event, Tracking(
            application_name=WorkflowTracker.__name__,
            notification_id=notification.id + 100))
    assert 'already projected by another process' in caplog.text
