"""Projection reads must not roll back the producer's shared event transaction."""

import itertools
import logging
from unittest.mock import MagicMock

import pytest
from eventsourcing.persistence import IntegrityError as EventSourcingIntegrityError
from eventsourcing.persistence import Tracking
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError

from biomero.constants import (IMAGE_IMPORT_SCRIPT, IMPORT_RESULTS_SCRIPT,
                               LAUNCHER_MARKER, LEGACY_CLAIMED_STATUS,
                               PROGRESS_DONE, PROGRESS_RETRIEVING,
                               PROGRESS_RUNNING, RUN_WF_SCRIPT,
                               workflow_status as wfs)
from biomero.database import (EngineManager, TaskExecution, WorkflowProgressView,
                              retry_on_database_conflict)
from biomero.eventsourcing import WorkflowTracker
from biomero.views import (JobAccounting, JobProgress, WorkflowAnalytics,
                           WorkflowProgress)

# The user's workflow task and the Slurm job states it reports.
USER_TASK_NAME = 'cellpose'
JOB_STATE_RUNNING = 'RUNNING'
JOB_STATE_CANCELLED = 'CANCELLED'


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


def test_database_tracking_conflict_is_raised_for_rollback(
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

    # Not recorded when processing starts, recorded (by the other process)
    # by the time the database refuses this one.
    recorded = itertools.cycle([False, True])
    monkeypatch.setattr(projection, '_record', database_conflict)
    monkeypatch.setattr(projection.recorder, 'has_tracking_id',
                        lambda *args: next(recorded))
    tracking = Tracking(application_name=WorkflowTracker.__name__,
                        notification_id=notification.id + 100)
    with pytest.raises(EventSourcingIntegrityError):
        projection.process_event(domain_event, tracking)

    # Raised, the conflict reaches the retry, which rolls the session back;
    # the retry then finds the event projected.
    rollback = MagicMock()
    monkeypatch.setattr(EngineManager, 'rollback', rollback)
    next(recorded)
    retry_on_database_conflict(max_retries=1, base_delay=0)(
        projection.process_event)(domain_event, tracking)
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

    # Not recorded when processing starts, recorded by the time it conflicts.
    recorded = iter([False, True])
    monkeypatch.setattr(projection, '_record', conflicting_record)
    monkeypatch.setattr(projection.recorder, 'has_tracking_id',
                        lambda *args: next(recorded))
    with caplog.at_level(logging.DEBUG, logger='biomero.views'):
        projection.process_event(domain_event, Tracking(
            application_name=WorkflowTracker.__name__,
            notification_id=notification.id + 100))
    assert 'already projected by another process' in caplog.text


# ------------------------------------------------------------------ #
# Creating commands are idempotent across database-conflict retries
# ------------------------------------------------------------------ #

def stored_topics(observer):
    """Short topic names of every stored event, in storage order."""
    with observer.connect() as connection:
        return [row.topic.rsplit('.', 1)[-1] for row in connection.execute(
            text('SELECT topic FROM workflowtracker_events ORDER BY id'))]


def conflict_on_tracking(monkeypatch, client, projection_cls, attempt):
    """Make one projection's tracking write fail in the database once.

    The projection's ``attempt``-th tracking write (0 is the first after
    this call) raises the conflict two processes inserting the same tracking
    row get: an event-sourcing ``IntegrityError`` with a database cause. The
    projections before it in the pipe have committed the shared session by
    then, so the producer's new events are already stored.

    Returns:
        dict: ``{'raised': n}``, the number of conflicts raised.
    """
    projection = runner_projection(client, projection_cls)
    record = projection._record
    calls = itertools.count()
    raised = {'raised': 0}

    def record_or_conflict(processing_event):
        if next(calls) == attempt:
            raised['raised'] += 1
            try:
                raise SQLAlchemyIntegrityError(
                    'INSERT', {}, Exception(
                        'duplicate key value violates unique constraint '
                        '"workflowanalytics_tracking_pkey"'))
            except SQLAlchemyIntegrityError as error:
                raise EventSourcingIntegrityError(error) from error
        return record(processing_event)

    monkeypatch.setattr(projection, '_record', record_or_conflict)
    return raised


def fail_commit(monkeypatch, attempt):
    """Make the ``attempt``-th ``EngineManager.commit`` (0 first) fail once.

    Like a real failed commit it rolls the session back, discarding the
    events that were not committed yet, then raises a retryable conflict.

    Returns:
        dict: ``{'raised': n}``, the number of failures raised.
    """
    commit = EngineManager.commit
    calls = itertools.count()
    raised = {'raised': 0}

    def commit_or_fail():
        if next(calls) == attempt:
            raised['raised'] += 1
            EngineManager.rollback()
            raise SQLAlchemyOperationalError(
                'COMMIT', {}, Exception(
                    'could not serialize access due to concurrent update'))
        return commit()

    monkeypatch.setattr(EngineManager, 'commit', staticmethod(commit_or_fail))
    return raised


def skip_all_projections(monkeypatch, client):
    """Let every projection skip new events, so none commits the session."""
    for projection_cls in PROJECTIONS:
        monkeypatch.setattr(runner_projection(client, projection_cls),
                            'is_already_projected', lambda tracking: True)


def test_initiate_workflow_retry_after_its_event_was_committed(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    client = make_client()
    raised = conflict_on_tracking(monkeypatch, client, WorkflowAnalytics, 0)

    workflow_id = client.workflowTracker.initiate_workflow('retried', '', 1, 1)

    assert raised['raised'] == 1
    assert stored_topics(observer) == ['WorkflowInitiated']
    assert events(observer, workflow_id) == [(0, 'WorkflowInitiated')]


def test_initiate_workflow_retry_after_its_commit_failed(
        tracking_database, monkeypatch):
    make_client, observer = tracking_database
    client = make_client()
    skip_all_projections(monkeypatch, client)
    raised = fail_commit(monkeypatch, 0)

    workflow_id = client.workflowTracker.initiate_workflow('retried', '', 1, 1)

    assert raised['raised'] == 1
    assert stored_topics(observer) == ['WorkflowInitiated']
    assert events(observer, workflow_id) == [(0, 'WorkflowInitiated')]
    assert client.workflowTracker.repository.get(workflow_id).name == 'retried'


def assert_one_task_added(client, observer, workflow_id, task_id):
    assert stored_topics(observer) == [
        'WorkflowInitiated', 'TaskCreated', 'TaskAdded']
    assert events(observer, task_id) == [(0, 'TaskCreated')]
    assert events(observer, workflow_id) == [
        (0, 'WorkflowInitiated'), (1, 'TaskAdded')]
    assert client.workflowTracker.repository.get(workflow_id).tasks == [task_id]


@pytest.mark.parametrize('attempt', [0, 1], ids=['TaskCreated', 'TaskAdded'])
def test_add_task_retry_after_its_event_was_committed(
        tracking_database, monkeypatch, attempt):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('task retried', '', 1, 1)
    raised = conflict_on_tracking(monkeypatch, client, WorkflowAnalytics,
                                  attempt)

    task_id = tracker.add_task_to_workflow(workflow_id, 'analysis', 'test',
                                           [], {})

    assert raised['raised'] == 1
    assert_one_task_added(client, observer, workflow_id, task_id)


@pytest.mark.parametrize('attempt', [0, 1], ids=['TaskCreated', 'TaskAdded'])
def test_add_task_retry_after_its_commit_failed(
        tracking_database, monkeypatch, attempt):
    make_client, observer = tracking_database
    client = make_client()
    tracker = client.workflowTracker
    workflow_id = tracker.initiate_workflow('task retried', '', 1, 1)
    skip_all_projections(monkeypatch, client)
    raised = fail_commit(monkeypatch, attempt)

    task_id = tracker.add_task_to_workflow(workflow_id, 'analysis', 'test',
                                           [], {})

    assert raised['raised'] == 1
    assert_one_task_added(client, observer, workflow_id, task_id)
