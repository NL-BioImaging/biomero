from datetime import datetime, timezone
import os
from unittest.mock import patch
import uuid
import pytest
import unittest.mock
from biomero.eventsourcing import Task, WorkflowTracker
from biomero_schema.zarr import CanonicalInput, CanonicalZarrSource, PixelIdentity
from biomero.views import JobAccounting, JobProgress, WorkflowAnalytics, WorkflowProgress
from biomero.database import (
    EngineManager,
    JobProgressView,
    JobView,
    TaskExecution,
    WorkflowProgressView,
)
from biomero.constants import (
    DATABASE_CONFLICT_MAX_RETRIES, DATABASE_READ_MAX_RETRIES,
    LAUNCHER_MARKER, launcher_params, workflow_status as wfs)
from uuid import UUID
import logging
from types import SimpleNamespace
from sqlalchemy.exc import IntegrityError
import psycopg2
from eventsourcing.system import System, SingleThreadedRunner

# Configure logging
logging.basicConfig(level=logging.INFO)


def test_metadata_maintenance_does_not_create_analysis_projection(workflow_tracker_and_workflow_progress):
    from biomero.maintenance import queue_metadata_refresh, pending_metadata_refreshes
    tracker, progress = workflow_tracker_and_workflow_progress
    request_id = queue_metadata_refresh(tracker, 1, 1, {'workers': 4})
    request = tracker.repository.get(request_id)
    request.started()
    request.progressed({'processed': 25, 'counts': {'updated': 25}})
    request.finished({'counts': {'failed': 0}})
    tracker.save(request)
    assert pending_metadata_refreshes(tracker)[1] == set()
    with EngineManager.get_session() as session:
        assert session.query(WorkflowProgressView).count() == 0


def test_storage_provenance_records_replayable_target_snapshot(workflow_tracker):
    tracker = workflow_tracker
    wid = tracker.initiate_workflow('run', 'test', 1, 1)
    tid = tracker.add_task_to_workflow(wid, 'SLURM_Import_Results.py', '1', {}, {})
    before = tracker.repository.get(tid).version
    evidence = {'storage': 'shallow-zarr', 'location': 'importer'}
    tracker.record_storage_provenance(tid, 'Plate:10', evidence)
    evidence['storage'] = 'full-zarr'
    task = tracker.repository.get(tid)
    assert task.storage_provenance['Plate:10']['storage'] == 'shallow-zarr'
    assert not getattr(tracker.repository.get(tid, version=before), 'storage_provenance', {})
    tracker.record_storage_provenance(tid, 'Plate:10', task.storage_provenance['Plate:10'])
    assert tracker.repository.get(tid).version == task.version

# Fixture for setting up the environment variables and session


@pytest.fixture(autouse=True)
def set_env_vars_and_session():
    # Set the necessary environment variables for testing
    os.environ["PERSISTENCE_MODULE"] = "eventsourcing_sqlalchemy"
    os.environ["SQLALCHEMY_URL"] = "sqlite:///:memory:"

    # Initialize the scoped session for testing
    EngineManager.create_scoped_session()

    # Yield control to the test function
    yield

    # Clean up environment variables after the test
    del os.environ["PERSISTENCE_MODULE"]
    del os.environ["SQLALCHEMY_URL"]

    # Close and clean up the database session
    EngineManager.close_engine()


@pytest.fixture
def workflow_tracker():
    # Fixture to set up the WorkflowTracker application
    return WorkflowTracker()


@pytest.fixture
def workflow_tracker_and_job_accounting():
    """Fixture to initialize System and SingleThreadedRunner with WorkflowTracker and JobAccounting."""
    # Create a System instance with the necessary components
    system = System(pipes=[[WorkflowTracker, JobAccounting]])
    runner = SingleThreadedRunner(system)
    runner.start()

    # Yield the instances of WorkflowTracker and JobAccounting
    yield runner.get(WorkflowTracker), runner.get(JobAccounting)

    # Cleanup after tests
    runner.stop()


@pytest.fixture
def workflow_tracker_and_job_progress():
    """Fixture to initialize System and SingleThreadedRunner with WorkflowTracker and JobProgress."""
    # Create a System instance with the necessary components
    system = System(pipes=[[WorkflowTracker, JobProgress]])
    runner = SingleThreadedRunner(system)
    runner.start()

    # Yield the instances of WorkflowTracker and JobProgress
    yield runner.get(WorkflowTracker), runner.get(JobProgress)

    # Cleanup after tests
    runner.stop()


@pytest.fixture
def workflow_tracker_and_workflow_progress():
    """Fixture to initialize System and SingleThreadedRunner with WorkflowTracker and JobProgress."""
    # Create a System instance with the necessary components
    system = System(pipes=[[WorkflowTracker, WorkflowProgress]])
    runner = SingleThreadedRunner(system)
    runner.start()

    # Yield the instances of WorkflowTracker and JobProgress
    yield runner.get(WorkflowTracker), runner.get(WorkflowProgress)

    # Cleanup after tests
    runner.stop()


@pytest.fixture
def workflow_tracker_and_workflow_analytics():
    """Fixture to initialize WorkflowTracker and WorkflowAnalytics."""
    # Create a System instance with the necessary components
    system = System(pipes=[[WorkflowTracker, WorkflowAnalytics]])
    runner = SingleThreadedRunner(system)
    runner.start()

    # Yield the instances of WorkflowTracker and WorkflowAnalytics
    yield runner.get(WorkflowTracker), runner.get(WorkflowAnalytics)

    # Cleanup after tests
    runner.stop()


def test_runner():
    # Create a System instance with the necessary components
    system = System(pipes=[[WorkflowTracker, JobAccounting]])
    runner = SingleThreadedRunner(system)
    runner.start()

    # Get the application
    wft = runner.get(WorkflowTracker)

    # when
    assert wft.closing.is_set() is False
    runner.stop()
    assert wft.closing.is_set() is True

    # runner.start()
    # wft2 = runner.get(WorkflowTracker)
    # assert wft2.closing.is_set() is False


def test_initiate_workflow(workflow_tracker):
    # Initiating a workflow
    workflow_id = workflow_tracker.initiate_workflow(
        name="Test Workflow",
        description="This is a test workflow",
        user=1,
        group=1
    )

    # Check if the returned ID is a valid UUID
    assert isinstance(workflow_id, UUID)

    # Check if the workflow has been added to the repository
    workflow = workflow_tracker.repository.get(workflow_id)
    assert workflow is not None
    assert workflow.name == "Test Workflow"
    assert workflow.description == "This is a test workflow"
    assert workflow.user == 1
    assert workflow.group == 1
    assert len(workflow.tasks) == 0  # Initially, no tasks should be present


def test_add_task_to_workflow(workflow_tracker):
    # Initiate a workflow
    workflow_id = workflow_tracker.initiate_workflow(
        name="Test Workflow with Task",
        description="Workflow description",
        user=1,
        group=1
    )

    # Add a task to the workflow
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )
    assert isinstance(task_id, UUID)

    # Check the task and workflow are updated
    workflow = workflow_tracker.repository.get(workflow_id)
    assert len(workflow.tasks) == 1
    assert workflow.tasks[0] == task_id
    task = workflow_tracker.repository.get(task_id)
    assert task.task_name == "Task 1"
    assert task.workflow_id == workflow_id


def test_record_canonical_inputs_on_workflow(workflow_tracker):
    workflow_id = workflow_tracker.initiate_workflow(
        name="Zarr workflow",
        description="Canonical input snapshot",
        user=1,
        group=1,
    )
    export_task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="_SLURM_Image_Transfer.py",
        task_version="1.0",
        input_data={"Image": [3207]},
        kwargs={},
    )
    identity = PixelIdentity(
        node_path=".",
        role="image",
        iscc_code="ISCC:KPIXEL",
        data_code="ISCC:GDATA",
        instance_code="ISCC:IINSTANCE",
        tool_version="0.1.0",
        imagewalk_revision="draft-2026-06",
        shape=(1, 1, 1, 16, 16),
        dtype="uint16",
        axes=("t", "c", "z", "y", "x"),
    )
    source = CanonicalZarrSource(
        storage_root="group-1-data",
        relative_path=".processed/Image-3207.g1.ome.zarr",
        node_path=".",
        source_object_type="Image",
        source_object_id=3207,
        source_generation=1,
        interchange_profile="ngff-0.4-zarr-v2",
        pixel_identity=identity,
        pixel_identity_origin="raw",
        canonical_pixel_verified=True,
    )
    canonical_input = CanonicalInput(
        ordinal=0,
        selected_object_type="Image",
        selected_object_id=3207,
        source=source,
    )

    workflow_tracker.record_canonical_inputs(
        workflow_id, export_task_id, [canonical_input]
    )

    snapshot = workflow_tracker.get_canonical_inputs(workflow_id)
    assert snapshot["export_task_id"] == export_task_id
    assert snapshot["inputs"] == [canonical_input.to_dict()]
    workflow = workflow_tracker.repository.get(workflow_id)
    assert workflow.canonical_inputs == [canonical_input.to_dict()]
    manifest = workflow_tracker.get_canonical_input_manifest(workflow_id)
    assert manifest.workflow_id == workflow_id
    assert manifest.export_task_id == export_task_id
    assert manifest.inputs == (canonical_input,)


def test_streams_without_the_newer_events_replay_with_empty_defaults(
    workflow_tracker,
):
    """Workflow and task streams that only hold the original events replay
    with an empty canonical snapshot and empty storage evidence."""
    workflow_id = workflow_tracker.initiate_workflow("Legacy", "", 1, 1)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "Export", "1", {}, {})
    topics = [n.topic.rsplit(".", 1)[-1] for n in
              workflow_tracker.notification_log.select(start=1, limit=10)]
    assert "CanonicalInputsRecorded" not in topics
    assert "StorageProvenanceRecorded" not in topics

    assert workflow_tracker.get_canonical_inputs(workflow_id) == {
        "export_task_id": None, "inputs": []}
    assert workflow_tracker.repository.get(task_id).storage_provenance == {}


def test_storage_provenance_events_replay_and_old_versions_stay_empty(
    workflow_tracker,
):
    workflow_id = workflow_tracker.initiate_workflow("wf", "", 1, 1)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "SLURM_Import_Results.py", "1", {}, {})
    before = workflow_tracker.repository.get(task_id).version
    workflow_tracker.record_storage_provenance(
        task_id, "Plate:1", {"storage": "full-zarr"})
    assert workflow_tracker.repository.get(
        task_id).storage_provenance == {"Plate:1": {"storage": "full-zarr"}}
    assert workflow_tracker.repository.get(
        task_id, version=before).storage_provenance == {}


def test_storage_provenance_with_a_non_string_target_key_is_recorded_once(
    workflow_tracker,
):
    workflow_id = workflow_tracker.initiate_workflow("wf", "", 1, 1)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "SLURM_Import_Results.py", "1", {}, {})
    evidence = {"storage": "full-zarr"}
    workflow_tracker.record_storage_provenance(task_id, 7, evidence)
    version = workflow_tracker.repository.get(task_id).version
    workflow_tracker.record_storage_provenance(task_id, 7, evidence)
    task = workflow_tracker.repository.get(task_id)
    assert task.version == version
    assert task.storage_provenance == {"7": evidence}


def test_canonical_input_invariants_are_enforced_by_the_aggregate(
    workflow_tracker,
):
    """Recording directly on the aggregate cannot bypass the rules."""
    workflow_id = workflow_tracker.initiate_workflow("wf", "", 1, 1)
    export_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "Export", "1", {}, {})
    workflow = workflow_tracker.repository.get(workflow_id)
    with pytest.raises(ValueError, match="does not belong"):
        workflow.record_canonical_inputs(uuid.uuid4(), [])
    assert workflow.record_canonical_inputs(export_id, [{"a": 1}]) is True
    assert workflow.record_canonical_inputs(export_id, [{"a": 1}]) is False
    with pytest.raises(ValueError, match="immutable"):
        workflow.record_canonical_inputs(export_id, [{"a": 2}])
    other_export = uuid.uuid4()
    workflow.tasks.append(other_export)
    with pytest.raises(ValueError, match="immutable"):
        workflow.record_canonical_inputs(other_export, [{"a": 1}])


def test_workflow_initiated_event_schema_stays_legacy_compatible(
    workflow_tracker,
):
    """Canonical defaults do not alter the persisted creation-event schema."""
    workflow_id = workflow_tracker.initiate_workflow(
        "Legacy-compatible workflow", "", 1, 1
    )
    notification = workflow_tracker.notification_log.select(
        start=1, limit=1
    )[0]

    assert b"canonical_inputs" not in notification.state
    workflow = workflow_tracker.repository.get(workflow_id)
    assert workflow.canonical_inputs == []
    assert workflow.canonical_inputs_export_task_id is None


def test_canonical_input_snapshot_rejects_task_from_another_workflow(
    workflow_tracker,
):
    first_workflow = workflow_tracker.initiate_workflow("First", "", 1, 1)
    second_workflow = workflow_tracker.initiate_workflow("Second", "", 1, 1)
    other_task = workflow_tracker.add_task_to_workflow(
        second_workflow, "Export", "1", {}, {}
    )

    with pytest.raises(ValueError, match="does not belong"):
        workflow_tracker.record_canonical_inputs(first_workflow, other_task, [])


def test_canonical_input_snapshot_is_immutable(workflow_tracker):
    workflow_id = workflow_tracker.initiate_workflow("First", "", 1, 1)
    first_task = workflow_tracker.add_task_to_workflow(
        workflow_id, "Export", "1", {}, {}
    )
    second_task = workflow_tracker.add_task_to_workflow(
        workflow_id, "Export retry", "1", {}, {}
    )
    workflow_tracker.record_canonical_inputs(workflow_id, first_task, [])

    # An exact retry is idempotent, but a different export cannot replace it.
    workflow_tracker.record_canonical_inputs(workflow_id, first_task, [])
    with pytest.raises(ValueError, match="immutable"):
        workflow_tracker.record_canonical_inputs(workflow_id, second_task, [])


def test_start_workflow(workflow_tracker, caplog):
    """
    Test starting a workflow and checking for the WorkflowStarted event.
    """
    # Enable capturing of log messages
    with caplog.at_level("DEBUG"):
        # Initiate a workflow
        workflow_id = workflow_tracker.initiate_workflow(
            name="Workflow to Start",
            description="Description of workflow",
            user=1,
            group=1
        )

        # Start the workflow
        workflow_tracker.start_workflow(workflow_id)

        # Verify the workflow has emitted the WorkflowStarted event via logs
        assert any(
            "Starting workflow" in record.message and str(
                workflow_id) in record.message
            for record in caplog.records
        )


def test_complete_workflow(workflow_tracker):
    # Initiate, start, and complete a workflow
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow to Complete",
        description="Description of workflow",
        user=1,
        group=1
    )
    workflow_tracker.start_workflow(workflow_id)
    workflow_tracker.complete_workflow(workflow_id)

    # Retrieve and print notifications
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)

    # Sort notifications by ID to ensure proper ordering
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Define the expected order of topics
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:WorkflowRun.WorkflowStarted',
        'biomero.eventsourcing:WorkflowRun.WorkflowCompleted',
    ]

    # Extract topics in the order of sorted notifications
    actual_topics = [
        notification.topic for notification in notifications_sorted]

    # Check if the actual topics match the expected topics
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )


def test_fail_workflow(workflow_tracker):
    # GIVEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow to Fail",
        description="Description of workflow",
        user=1,
        group=1
    )

    # WHEN the workflow is marked as failed
    workflow_tracker.fail_workflow(workflow_id, error_message="Some error")

    # THEN verify the workflow has a failure notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:WorkflowRun.WorkflowFailed'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # Verify the failure notification contains the correct error message
    failure_notification = next(
        (n for n in notifications_sorted if n.topic ==
         'biomero.eventsourcing:WorkflowRun.WorkflowFailed'),
        None
    )
    assert failure_notification is not None, "Expected a WorkflowFailed notification"

    # Decode the state to verify the error message
    state_str = failure_notification.state.decode('utf-8')
    assert '"error_message":"Some error"' in state_str, (
        f"Expected 'error_message: Some error', but got: {state_str}"
    )


def test_complete_task(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )

    # WHEN the task is started and then completed
    workflow_tracker.start_task(task_id)
    workflow_tracker.complete_task(
        task_id, message="Task completed successfully")

    # THEN verify the task completion notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.TaskStarted',
        'biomero.eventsourcing:Task.TaskCompleted'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the task is marked as completed
    task = workflow_tracker.repository.get(task_id)
    assert task.result_message == "Task completed successfully"


def test_fail_task(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )

    # WHEN the task is failed
    workflow_tracker.fail_task(
        task_id, error_message="Task failed due to an error")

    # THEN verify the task failure notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.TaskFailed'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the task is marked as failed
    task: Task = workflow_tracker.repository.get(task_id)
    assert task.result_message == "Task failed due to an error"


def test_add_job_id(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )

    # WHEN a job ID is added to the task
    job_id = "12345"
    workflow_tracker.add_job_id(task_id, slurm_job_id=job_id)

    # THEN verify the job ID addition notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.JobIdAdded'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the job ID is added correctly
    task = workflow_tracker.repository.get(task_id)
    assert task.job_ids == [job_id]


def test_add_result(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )
    expected_result = {
        "command": "lss -lah",
        "env": "MY_PASS=SECRET",
        "stdout": "\n",
        "stderr": "oops did you mean ls?"
    }

    # Mock the Result object from the fabric library
    with patch('fabric.Result') as MockResult:
        # Create a mock instance with specific return values
        mock_result = MockResult.return_value
        mock_result.command = "lss -lah"
        mock_result.env = "MY_PASS=SECRET"
        mock_result.stdout = "\n"
        mock_result.stderr = "oops did you mean ls?"

        # WHEN a result is added to the task
        workflow_tracker.add_result(task_id, mock_result)

    # THEN verify the result addition notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.ResultAdded'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the result is added correctly
    task = workflow_tracker.repository.get(task_id)
    assert task.results == [expected_result]


def test_update_task_status(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )

    # WHEN the task status is updated
    workflow_tracker.update_task_status(task_id, status="In Progress")

    # THEN verify the task status update notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.StatusUpdated'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the status is updated correctly
    task = workflow_tracker.repository.get(task_id)
    assert task.status == "In Progress"


def test_update_task_progress(workflow_tracker):
    # GIVEN a workflow with a task
    workflow_id = workflow_tracker.initiate_workflow(
        name="Workflow with Task",
        description="Description of workflow",
        user=1,
        group=1
    )
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="Task 1",
        task_version="1.0",
        input_data={"input_key": "input_value"},
        kwargs={}
    )

    # WHEN the task progress is updated
    workflow_tracker.update_task_progress(task_id, progress="50%")

    # THEN verify the task progress update notification
    notifications = workflow_tracker.notification_log.select(start=1, limit=10)
    notifications_sorted = sorted(notifications, key=lambda n: n.id)

    # Expected topics in the order they should appear
    expected_topics = [
        'biomero.eventsourcing:WorkflowRun.WorkflowInitiated',
        'biomero.eventsourcing:Task.TaskCreated',
        'biomero.eventsourcing:WorkflowRun.TaskAdded',
        'biomero.eventsourcing:Task.ProgressUpdated'
    ]

    # Verify the order of notification topics
    actual_topics = [n.topic for n in notifications_sorted]
    assert actual_topics == expected_topics, (
        f"Expected topics order: {expected_topics}, but got: {actual_topics}"
    )

    # THEN Verify the progress is updated correctly
    task = workflow_tracker.repository.get(task_id)
    assert task.progress == "50%"


def test_job_acc_workflow_initiated(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # WHEN a new workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow("Test Workflow",
                                                     "Test Description",
                                                     user=1,
                                                     group=2)

    # THEN verify internal state in JobAccounting
    assert workflow_id in job_accounting.workflows
    assert job_accounting.workflows[workflow_id] == {"user": 1, "group": 2}


def test_job_acc_task_added(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # WHEN a new workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow("Test Workflow",
                                                     "Test Description",
                                                     user=1,
                                                     group=2)
    # And a task is added
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id=workflow_id,
        task_name="task",
        task_version="v1",
        input_data={"foo": "bar"},
        kwargs={"bar": "baz"}
    )

    # THEN verify internal state in JobAccounting
    assert workflow_id in job_accounting.workflows
    assert job_accounting.workflows[workflow_id] == {"user": 1, "group": 2}
    assert job_accounting.tasks[task_id] == workflow_id


def test_job_acc_job_id_added(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Add a job ID to the task
    job_id = "12345"
    workflow_tracker.add_job_id(task_id, job_id)

    # THEN verify internal state in JobAccounting
    assert job_id in job_accounting.jobs
    assert job_accounting.jobs[job_id] == (task_id, 1, 2)

    # Verify the JobView entry using SQLAlchemy
    with EngineManager.get_session() as session:
        job_view_entry = session.query(JobView).filter_by(
            slurm_job_id=job_id).first()
        assert job_view_entry is not None
        # Assuming job_id is stored as an integer
        assert job_view_entry.slurm_job_id == int(job_id)
        assert job_view_entry.user == 1
        assert job_view_entry.group == 2


def test_job_acc_update_view_table(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # WHEN updating the view table with job information
    job_id = "67890"
    user = 1
    group = 2
    job_accounting.update_view_table(job_id=job_id, user=user, group=group, 
                                     task_id=uuid.uuid4())

    # THEN verify the JobView entry using SQLAlchemy
    with EngineManager.get_session() as session:
        job_view_entry = session.query(JobView).filter_by(
            slurm_job_id=int(job_id)).first()
        assert job_view_entry is not None
        assert job_view_entry.slurm_job_id == int(job_id)
        assert job_view_entry.user == user
        assert job_view_entry.group == group


def test_job_acc_get_jobs_for_user(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # Simulate adding jobs
    job_accounting.update_view_table(job_id=100, user=1, group=2, 
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=200, user=1, group=2, 
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=300, user=2, group=3, 
                                     task_id=uuid.uuid4())

    # WHEN retrieving jobs for a specific user
    jobs = job_accounting.get_jobs(user=1)

    # THEN verify the jobs are correctly retrieved
    assert jobs == {1: [100, 200]}

    # Verify JobView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_views = session.query(JobView).filter(JobView.user == 1).all()
        job_ids = [job_view.slurm_job_id for job_view in job_views]
        assert set(job_ids) == {100, 200}


def test_job_acc_get_jobs_for_group(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # Simulate adding jobs
    job_accounting.update_view_table(job_id=400, user=1, group=2,
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=500, user=2, group=2,
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=600, user=2, group=3,
                                     task_id=uuid.uuid4())

    # WHEN retrieving jobs for a specific group
    jobs = job_accounting.get_jobs(group=2)

    # THEN verify the jobs are correctly retrieved
    assert jobs == {None: [400, 500]}

    # Verify JobView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_views = session.query(JobView).filter(JobView.group == 2).all()
        job_ids = [job_view.slurm_job_id for job_view in job_views]
        assert set(job_ids) == {400, 500}


def test_job_acc_get_jobs_all(workflow_tracker_and_job_accounting):
    # GIVEN a WorkflowTracker event system and job accounting listener
    workflow_tracker: WorkflowTracker
    job_accounting: JobAccounting
    workflow_tracker, job_accounting = workflow_tracker_and_job_accounting

    # Simulate adding jobs
    job_accounting.update_view_table(job_id=700, user=1, group=2,
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=800, user=1, group=2,
                                     task_id=uuid.uuid4())
    job_accounting.update_view_table(job_id=900, user=2, group=3,
                                     task_id=uuid.uuid4())

    # WHEN retrieving all jobs
    jobs = job_accounting.get_jobs()

    # THEN verify the jobs are correctly grouped by user
    assert jobs == {1: [700, 800], 2: [900]}

    # Verify JobView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_views = session.query(JobView).all()
        user_jobs = {}
        for job_view in job_views:
            if job_view.user not in user_jobs:
                user_jobs[job_view.user] = []
            user_jobs[job_view.user].append(job_view.slurm_job_id)
        assert user_jobs == {1: [700, 800], 2: [900]}


def test_workflow_progress_workflow_initiated(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # THEN verify internal state in WorkflowProgress
    assert workflow_id in workflow_progress.workflows
    assert workflow_progress.workflows[workflow_id]["status"] == wfs.INITIALIZING
    assert workflow_progress.workflows[workflow_id]["progress"] == "0%"
    assert workflow_progress.workflows[workflow_id]["user"] == 1
    assert workflow_progress.workflows[workflow_id]["group"] == 2


def test_workflow_progress_workflow_completed(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # Complete the workflow
    workflow_tracker.complete_workflow(workflow_id)

    # THEN verify internal state in WorkflowProgress
    assert workflow_id in workflow_progress.workflows
    assert workflow_progress.workflows[workflow_id]["status"] == wfs.DONE
    assert workflow_progress.workflows[workflow_id]["progress"] == "100%"


def test_workflow_progress_workflow_failed(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # Mark the workflow as failed
    error_message = "An error occurred"
    workflow_tracker.fail_workflow(workflow_id, error_message)

    # THEN verify internal state in WorkflowProgress
    assert workflow_id in workflow_progress.workflows
    assert workflow_progress.workflows[workflow_id]["status"] == wfs.FAILED


def test_workflow_progress_task_added(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # Add a task to the workflow
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})

    # THEN verify internal state in WorkflowProgress
    assert task_id in workflow_progress.tasks
    assert workflow_progress.tasks[task_id]["workflow_id"] == workflow_id
    assert workflow_progress.workflows[workflow_id]["task"] == "task1"

    # TaskAdded must persist the task change, not just retain it in memory.
    with EngineManager.get_session() as session:
        workflow_view = session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()
        assert workflow_view.task == "task1"
        assert workflow_view.main_task_name == "task1"


def test_workflow_progress_task_started_persists_phase(
        workflow_tracker_and_workflow_progress):
    workflow_tracker, workflow_progress = (
        workflow_tracker_and_workflow_progress)
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "_SLURM_Image_Transfer.py", "v1", {}, {})

    workflow_tracker.start_task(task_id)

    assert workflow_progress.workflows[workflow_id]["status"] == (
        wfs.TRANSFERRING)
    assert workflow_progress.workflows[workflow_id]["progress"] == "5%"
    with EngineManager.get_session() as session:
        workflow_view = session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()
        assert workflow_view.task == "_SLURM_Image_Transfer.py"
        assert workflow_view.status == wfs.TRANSFERRING
        assert workflow_view.progress == "5%"

    conversion_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "SLURM_Remote_Conversion.py", "v1", {}, {})
    workflow_tracker.start_task(conversion_id)

    with EngineManager.get_session() as session:
        workflow_view = session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()
        assert workflow_view.task == "SLURM_Remote_Conversion.py"
        assert workflow_view.status == wfs.CONVERTING
        assert workflow_view.progress == "25%"


@pytest.mark.parametrize("claim", ["legacy_status", "claim_event"])
def test_workflow_progress_ignores_detached_launcher_claim(
        workflow_tracker_and_workflow_progress, claim):
    workflow_tracker, workflow_progress = (
        workflow_tracker_and_workflow_progress)
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    launcher_id = workflow_tracker.add_task_to_workflow(
        workflow_id,
        "SLURM_Run_Workflow.py",
        "v1",
        {},
        {"_biomero_detached_launcher": "v1"},
    )

    if claim == "legacy_status":
        # How the 2.9 betas recorded a claim.
        workflow_tracker.update_task_status(launcher_id, "CLAIMED")
    else:
        assert workflow_tracker.claim_launcher_task(launcher_id, "supervisor")

    assert workflow_progress.workflows[workflow_id]["status"] == (
        wfs.INITIALIZING)
    assert workflow_progress.workflows[workflow_id]["progress"] == "0%"
    with EngineManager.get_session() as session:
        workflow_view = session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()
        assert workflow_view.status == wfs.INITIALIZING
        assert workflow_view.progress == "0%"


def test_workflow_progress_reconstructs_main_task_after_restart(
        workflow_tracker_and_workflow_progress):
    workflow_tracker, workflow_progress = (
        workflow_tracker_and_workflow_progress)
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    workflow_tracker.add_task_to_workflow(
        workflow_id, "_SLURM_Image_Transfer.py", "v1", {}, {})
    workflow_tracker.add_task_to_workflow(
        workflow_id, "simple-zarr-plate-processor", "v1", {}, {})
    workflow_tracker.add_task_to_workflow(
        workflow_id, "SLURM_Import_Results.py", "v1", {}, {})

    # Model a restarted projection whose dictionaries contain no task history.
    workflow_progress.workflows.clear()
    workflow_progress.tasks.clear()
    with patch(
            "biomero.views.tracker_repository",
            return_value=workflow_tracker.repository):
        workflow_progress.resolve_workflow(workflow_id)
        workflow_progress.update_view_table(workflow_id)

    with EngineManager.get_session() as session:
        workflow_view = session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()
        assert workflow_view.main_task_name == "simple-zarr-plate-processor"


def _run_failing_conversion(tracker, workflows=None, launcher=True):
    """Run a workflow whose conversion fails before any analysis task."""
    workflow_id = tracker.initiate_workflow("Slurm Workflow", "", user=1, group=2)
    if launcher:
        tracker.add_task_to_workflow(
            workflow_id, "SLURM_Run_Workflow.py", "v1", {},
            {LAUNCHER_MARKER: "v1",
             launcher_params.WORKFLOWS: workflows or ["cellpose"]})
    for task_name in ("_SLURM_Image_Transfer.py",
                      "SLURM_Remote_Conversion.py", "CONVERT_ZARR_TO_TIFF"):
        task_id = tracker.add_task_to_workflow(
            workflow_id, task_name, "v1", {}, {})
        tracker.start_task(task_id)
    tracker.fail_task(task_id, "conversion failed")
    tracker.fail_workflow(workflow_id, "conversion failed")
    return workflow_id


def _workflow_view(workflow_id):
    with EngineManager.get_session() as session:
        return session.query(WorkflowProgressView).filter_by(
            workflow_id=workflow_id).one()


def test_main_task_name_is_the_chosen_workflow_when_conversion_fails(
        workflow_tracker_and_workflow_progress):
    tracker, progress = workflow_tracker_and_workflow_progress
    workflow_id = _run_failing_conversion(tracker)
    workflow_view = _workflow_view(workflow_id)
    assert workflow_view.main_task_name == "cellpose"
    assert workflow_view.task == "CONVERT_ZARR_TO_TIFF"
    assert workflow_view.status == wfs.FAILED

    # After a restart the chosen workflow is read back from the aggregate.
    progress.workflows.clear()
    progress.tasks.clear()
    with patch("biomero.views.tracker_repository",
               return_value=tracker.repository):
        progress.resolve_workflow(workflow_id)
        progress.update_view_table(workflow_id)
    assert _workflow_view(workflow_id).main_task_name == "cellpose"


def test_main_task_name_is_empty_without_analysis_or_launcher(
        workflow_tracker_and_workflow_progress):
    tracker, _ = workflow_tracker_and_workflow_progress
    workflow_id = _run_failing_conversion(tracker, launcher=False)
    assert _workflow_view(workflow_id).main_task_name is None


def test_main_task_name_of_a_queued_run_is_the_first_chosen_workflow(
        workflow_tracker_and_workflow_progress):
    tracker, _ = workflow_tracker_and_workflow_progress
    workflow_id = tracker.initiate_workflow("Slurm Workflow", "", user=1, group=2)
    tracker.add_task_to_workflow(
        workflow_id, "SLURM_Run_Workflow.py", "v1", {},
        {LAUNCHER_MARKER: "v1",
         launcher_params.WORKFLOWS: ["cellpose", "nuclei"]})
    assert _workflow_view(workflow_id).main_task_name == "cellpose"

    tracker.add_task_to_workflow(workflow_id, "nuclei", "v1", {}, {})
    assert _workflow_view(workflow_id).main_task_name == "nuclei"


def test_remote_shallower_does_not_change_analysis_progress(
        workflow_tracker_and_workflow_progress):
    tracker, progress = workflow_tracker_and_workflow_progress
    workflow_id = tracker.initiate_workflow('analysis', '', user=1, group=2)
    main = tracker.add_task_to_workflow(workflow_id, 'analysis', 'v1', {}, {})
    tracker.start_task(main)
    tracker.update_task_progress(main, '70%')
    before = dict(progress.workflows[workflow_id])
    helper = tracker.add_task_to_workflow(
        workflow_id, '_SLURM_Remote_Shallower', '0.1.0', {}, {})
    tracker.start_task(helper)
    tracker.update_task_status(helper, 'RUNNING')
    tracker.update_task_progress(helper, '5%')
    tracker.complete_task(helper, '{}')
    assert progress.workflows[workflow_id] == before

def test_workflow_progress_task_status_updated(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Update the task status
    status = "InProgress"
    workflow_tracker.update_task_status(task_id, status)

    # THEN verify internal state in WorkflowProgress
    assert task_id in workflow_progress.tasks
    assert workflow_progress.tasks[task_id]["workflow_id"] == workflow_id
    assert workflow_progress.workflows[workflow_id]["status"] == wfs.JOB_STATUS + status


def test_workflow_progress_task_progress_updated(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Update the task progress
    progress = "25%"
    workflow_tracker.update_task_progress(task_id, progress)

    # THEN verify internal state in WorkflowProgress
    assert workflow_progress.tasks[task_id]["progress"] == progress
    assert workflow_progress.workflows[workflow_id]["task_progress"] == progress


def test_workflow_progress_all_statuses(workflow_tracker_and_workflow_progress):
    # GIVEN a WorkflowTracker event system and workflow progress listener
    workflow_tracker: WorkflowTracker
    workflow_progress: WorkflowProgress
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # Add tasks with names that will trigger all branches
    task_names = [
        ('_SLURM_Image_Transfer.py', 'InProgress'),
        ('convert_image', 'InProgress'),  # should match the convert_ condition
        ('SLURM_Get_Results.py', 'InProgress'),
        ('SLURM_Run_Workflow.py', 'InProgress'),
        ('unknown_task', 'InProgress')
    ]

    for task_name, status in task_names:
        task_id = workflow_tracker.add_task_to_workflow(workflow_id, task_name, "v1", {"foo": "bar"}, {"bar": "baz"})
        workflow_tracker.update_task_status(task_id, status)  # Update status to trigger logic

        # Check expected status and progress after each update
        if task_name == '_SLURM_Image_Transfer.py':
            expected_status = wfs.TRANSFERRING
            expected_progress = "5%"
        elif task_name.startswith('convert_'):
            expected_status = wfs.CONVERTING
            expected_progress = "25%"
        elif task_name == 'SLURM_Get_Results.py':
            expected_status = wfs.RETRIEVING
            expected_progress = "90%"
        elif task_name == 'SLURM_Run_Workflow.py':
            expected_status = wfs.RUNNING
            expected_progress = "50%"
        else:
            expected_status = wfs.JOB_STATUS + status
            expected_progress = "50%"

        # Validate after each task status update
        assert workflow_progress.workflows[workflow_id]["status"] == expected_status
        assert workflow_progress.workflows[workflow_id]["progress"] == expected_progress

    # Introduce task progress for interpolation
    # Assume a task that updates its progress
    task_id = workflow_tracker.add_task_to_workflow(workflow_id, 'some_task', "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_tracker.update_task_progress(task_id, "43%")  # Simulate a progress update of 43%

    # Trigger the status update for the last task
    workflow_tracker.update_task_status(task_id, 'InProgress')

    # Check the workflow's updated progress using interpolation
    expected_interpolated_progress = "67.2%"

    # Assert final workflow status and interpolated progress
    assert workflow_progress.workflows[workflow_id]["status"] == wfs.JOB_STATUS + 'InProgress'  # Final expected status
    assert workflow_progress.workflows[workflow_id]["progress"] == expected_interpolated_progress  # Check interpolated progress


def test_workflow_progress_roi_postprocessing(workflow_tracker_and_workflow_progress):
    workflow_tracker, workflow_progress = workflow_tracker_and_workflow_progress
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2
    )

    for task_name in ("SLURM_Get_Results.py", "SLURM_Import_Results.py"):
        task_id = workflow_tracker.add_task_to_workflow(
            workflow_id, task_name, "v1", {}, {}
        )
        workflow_tracker.update_task_status(task_id, wfs.POSTPROCESSING)

        assert workflow_progress.workflows[workflow_id]["status"] == wfs.POSTPROCESSING
        assert workflow_progress.workflows[workflow_id]["progress"] == "95%"


def test_job_progress_job_id_added(workflow_tracker_and_job_progress):
    # GIVEN a WorkflowTracker event system and job progress listener
    workflow_tracker: WorkflowTracker
    job_progress: JobProgress
    workflow_tracker, job_progress = workflow_tracker_and_job_progress

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Add a job ID to the task
    job_id = "12345"
    workflow_tracker.add_job_id(task_id, job_id)

    # THEN verify internal state in JobProgress
    assert task_id in job_progress.task_to_job
    assert job_progress.task_to_job[task_id] == job_id

    # Verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_views = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).all()
        assert len(job_progress_views) == 0


def test_job_progress_status_updated(workflow_tracker_and_job_progress):
    # GIVEN a WorkflowTracker event system and job progress listener
    workflow_tracker: WorkflowTracker
    job_progress: JobProgress
    workflow_tracker, job_progress = workflow_tracker_and_job_progress

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Add a job ID to the task
    job_id = 200
    workflow_tracker.add_job_id(task_id, job_id)

    # Update the task status
    status = "InProgress"
    workflow_tracker.update_task_status(task_id, status)

    # THEN verify internal state in JobProgress
    assert job_id in job_progress.job_status
    assert job_progress.job_status[job_id]["status"] == status

    # Verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_views = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).all()
        assert len(job_progress_views) == 1  # Expecting exactly one entry
        job_progress_view = job_progress_views[0]
        assert job_progress_view.slurm_job_id == job_id
        assert job_progress_view.status == status
        assert job_progress_view.progress is None  # No progress set in this test

    # Update the task status
    status = "COMPLETED"
    workflow_tracker.update_task_status(task_id, status)

    # THEN verify internal state in JobProgress
    assert job_id in job_progress.job_status
    assert job_progress.job_status[job_id]["status"] == status

    # Verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_views = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).all()
        assert len(job_progress_views) == 1  # Expecting exactly one entry
        job_progress_view = job_progress_views[0]
        assert job_progress_view.slurm_job_id == job_id
        assert job_progress_view.status == status
        assert job_progress_view.progress is None  # No progress set in this test


def test_job_progress_progress_updated(workflow_tracker_and_job_progress):
    # GIVEN a WorkflowTracker event system and job progress listener
    workflow_tracker: WorkflowTracker
    job_progress: JobProgress
    workflow_tracker, job_progress = workflow_tracker_and_job_progress

    # WHEN a workflow is initiated and a task is added
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})

    # Add a job ID to the task
    job_id = 12345  # Use a simple integer for the job ID
    workflow_tracker.add_job_id(task_id, job_id)

    # Update the task progress
    progress = "50%"
    workflow_tracker.update_task_progress(task_id, progress)

    # THEN verify internal state in JobProgress
    assert job_id in job_progress.job_status
    assert job_progress.job_status[job_id]["progress"] == progress

    # Verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_views = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).all()
        assert len(job_progress_views) == 1
        job_progress_view = job_progress_views[0]
        assert job_progress_view.slurm_job_id == job_id
        assert job_progress_view.status == "UNKNOWN"
        assert job_progress_view.progress == progress

    # Update the task progress
    progress = "100%"
    workflow_tracker.update_task_progress(task_id, progress)

    # THEN verify internal state in JobProgress
    assert job_id in job_progress.job_status
    assert job_progress.job_status[job_id]["progress"] == progress

    # Verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_views = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).all()
        assert len(job_progress_views) == 1
        job_progress_view = job_progress_views[0]
        assert job_progress_view.slurm_job_id == job_id
        assert job_progress_view.status == "UNKNOWN"
        assert job_progress_view.progress == progress


def test_job_progress_update_view_table(workflow_tracker_and_job_progress):
    # GIVEN a WorkflowTracker event system and job progress listener
    workflow_tracker: WorkflowTracker
    job_progress: JobProgress
    workflow_tracker, job_progress = workflow_tracker_and_job_progress

    # WHEN a job status is set
    job_id = 12345
    job_progress.job_status[job_id] = {"status": "RUNNING", "progress": "50%"}

    # Force update to the view table
    job_progress.update_view_table(job_id)

    # THEN verify JobProgressView entries using SQLAlchemy
    with EngineManager.get_session() as session:
        job_progress_view = session.query(JobProgressView).filter(
            JobProgressView.slurm_job_id == job_id).one_or_none()
        assert job_progress_view is not None
        assert job_progress_view.slurm_job_id == job_id
        assert job_progress_view.status == "RUNNING"
        assert job_progress_view.progress == "50%"


def test_job_progress_update_view_table_failed(workflow_tracker_and_job_progress, caplog):
    # GIVEN a WorkflowTracker event system and job progress listener
    workflow_tracker: WorkflowTracker
    job_progress: JobProgress
    workflow_tracker, job_progress = workflow_tracker_and_job_progress

    # WHEN a job status is not set (invalid data that will cause IntegrityError)
    job_id = 12345
    job_progress.job_status[job_id] = {"status": None, "progress": "50%"}

    # THEN the update should fail and raise IntegrityError after retry attempts
    with caplog.at_level("WARNING"):
        with pytest.raises(IntegrityError, match="NOT NULL constraint failed"):
            job_progress.update_view_table(job_id)

    # AND it should log the failure attempts and final failure
    assert "Database operation failed after" in caplog.text


def test_wfanalytics_workflow_initiated(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # THEN verify internal state in WorkflowAnalytics
    assert workflow_id in workflow_analytics.workflows
    assert workflow_analytics.workflows[workflow_id] == {"user": 1, "group": 2}


def test_wfanalytics_task_added(workflow_tracker_and_workflow_analytics, caplog):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated and a task is added
    before = datetime.now(timezone.utc)
    with caplog.at_level("DEBUG"):
        workflow_id = workflow_tracker.initiate_workflow(
            "Test Workflow", "Test Description", user=1, group=2)
        task_id = workflow_tracker.add_task_to_workflow(
            workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})  # both

    # THEN verify internal state in WorkflowAnalytics
    assert task_id in workflow_analytics.tasks
    task_info = workflow_analytics.tasks[task_id]
    assert task_info["wf_id"] == workflow_id
    assert task_info["task_name"] == "task"
    assert task_info["task_version"] == "v1"
    assert task_info["status"] == "CREATED"
    now = datetime.now(timezone.utc)
    assert task_info["start_time"] >= before
    assert task_info["start_time"] <= now
    wf_info = workflow_analytics.workflows[workflow_id]
    assert wf_info["user"] == 1
    assert wf_info["group"] == 2
    wf_id = workflow_analytics.tasks.get(task_id).get("wf_id")
    assert wf_id == workflow_id
    assert wf_id in workflow_analytics.workflows
    assert workflow_analytics.workflows[wf_id]["user"] == 1

    # TaskAdded must persist the now-known workflow ownership.
    with EngineManager.get_session() as session:
        task_execution = session.query(TaskExecution).filter_by(
            task_id=task_id).one()
        assert task_execution.user_id == 1
        assert task_execution.group_id == 2

    # THEN check logs for WorkflowInitiated event
    assert f"Workflow initiated: wf_id={workflow_id}, user=1, group=2" in caplog.text

    # THEN check logs for TaskAdded event
    assert f"Task added: task_id={task_id}, wf_id={workflow_id}" in caplog.text

    # THEN check logs for TaskCreated event
    assert f"Task created: task_id={task_id}, task_name=task, timestamp=" in caplog.text


def test_wfanalytics_task_created(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated and a task is created
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_tracker.update_task_progress(task_id, "CREATED")

    # THEN verify internal state in WorkflowAnalytics
    assert task_id in workflow_analytics.tasks
    task_info = workflow_analytics.tasks[task_id]
    assert task_info["wf_id"] == workflow_id
    assert task_info["task_name"] == "task"
    assert task_info["task_version"] == "v1"
    assert task_info["status"] == "CREATED"
    assert task_info["start_time"] is not None
    wf_info = workflow_analytics.workflows[workflow_id]
    assert wf_info["user"] == 1
    assert wf_info["group"] == 2
    wf_id = workflow_analytics.tasks.get(task_id).get("wf_id")
    assert wf_id == workflow_id
    assert wf_id in workflow_analytics.workflows
    assert workflow_analytics.workflows[wf_id]["user"] == 1


def test_wfanalytics_task_started_uses_actual_start_time(
        workflow_tracker_and_workflow_analytics):
    workflow_tracker, workflow_analytics = (
        workflow_tracker_and_workflow_analytics)
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {}, {})
    created_time = workflow_analytics.tasks[task_id]["start_time"]

    workflow_tracker.start_task(task_id)

    started_time = workflow_analytics.tasks[task_id]["start_time"]
    assert started_time >= created_time
    with EngineManager.get_session() as session:
        task_execution = session.query(TaskExecution).filter_by(
            task_id=task_id).one()
        assert task_execution.start_time == started_time.replace(tzinfo=None)


def test_wfanalytics_task_completed(workflow_tracker_and_workflow_analytics, caplog):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated and a task is completed
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})
    with caplog.at_level("DEBUG"):
        workflow_tracker.complete_task(task_id, "done")

    # THEN verify internal state in WorkflowAnalytics
    assert task_id in workflow_analytics.tasks
    task_info = workflow_analytics.tasks[task_id]
    assert task_info["wf_id"] == workflow_id
    assert task_info["task_name"] == "task"
    assert task_info["task_version"] == "v1"
    assert task_info["status"] == "CREATED"
    assert task_info["start_time"] is not None

    # Verify TaskExecution entries using SQLAlchemy
    with EngineManager.get_session() as session:
        task_execution: TaskExecution = session.query(TaskExecution).filter_by(
            task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.task_id == task_id
        assert task_execution.task_name == "task"
        assert task_execution.task_version == "v1"
        assert task_execution.status == "CREATED"
        assert task_execution.start_time is not None
        assert task_execution.end_time is not None
        assert task_execution.user_id == 1
        assert task_execution.group_id == 2

    # THEN
    completed = task_info["end_time"]
    assert f"Task completed: task_id={task_id}, end_time={completed}" in caplog.text

def test_wfanalytics_task_failed(workflow_tracker_and_workflow_analytics, caplog):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated and a task is completed
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})
    with caplog.at_level("DEBUG"):
        error_message = "failed"
        workflow_tracker.fail_task(task_id, error_message)

    # THEN verify internal state in WorkflowAnalytics
    assert task_id in workflow_analytics.tasks
    task_info = workflow_analytics.tasks[task_id]
    assert task_info["wf_id"] == workflow_id
    assert task_info["task_name"] == "task"
    assert task_info["task_version"] == "v1"
    assert task_info["status"] == "CREATED"
    assert task_info["start_time"] is not None
    assert task_info["end_time"] is not None
    assert task_info["error_type"] == error_message

    # Verify TaskExecution entries using SQLAlchemy
    with EngineManager.get_session() as session:
        task_execution: TaskExecution = session.query(TaskExecution).filter_by(
            task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.task_id == task_id
        assert task_execution.task_name == "task"
        assert task_execution.task_version == "v1"
        assert task_execution.status == "CREATED"
        assert task_execution.start_time is not None
        assert task_execution.end_time is not None
        assert task_execution.error_type == error_message
        assert task_execution.user_id == 1
        assert task_execution.group_id == 2

    # THEN
    t_failed = task_info["end_time"]
    assert f"Task failed: task_id={task_id}, end_time={t_failed}, error={error_message}" in caplog.text


def test_wfanalytics_update_view_table(workflow_tracker_and_workflow_analytics, caplog):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # WHEN a workflow is initiated and a task is created
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)
    task_id = workflow_tracker.add_task_to_workflow(
        workflow_id, "task", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_tracker.update_task_progress(task_id, "CREATED")

    # Verify TaskExecution entries using SQLAlchemy
    with EngineManager.get_session() as session:
        task_execution: TaskExecution = session.query(TaskExecution).filter_by(
            task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.task_id == task_id
        assert task_execution.task_name == "task"
        assert task_execution.task_version == "v1"
        assert task_execution.status == "CREATED"
        assert task_execution.start_time is not None
        assert task_execution.user_id == 1
        assert task_execution.group_id == 2

    # Verify that the entry was added to the SQLAlchemy table
    workflow_analytics.update_view_table(task_id)

    with EngineManager.get_session() as session:
        # Ensure the new task is inserted
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.task_id == task_id
        assert task_execution.task_name == "task"
        assert task_execution.task_version == "v1"
        assert task_execution.status == "CREATED"
        assert task_execution.start_time is not None
        assert task_execution.user_id == 1
        assert task_execution.group_id == 2

    # Update the task status
    workflow_tracker.update_task_status(task_id, "RUNNING")
    workflow_analytics.tasks[task_id]["status"] = "RUNNING"
    workflow_analytics.update_view_table(task_id)

    with EngineManager.get_session() as session:
        # Ensure the status was updated
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.status == "RUNNING"

    # Update the task's name and version
    workflow_analytics.tasks[task_id]["task_name"] = "updated_task"
    workflow_analytics.tasks[task_id]["task_version"] = "v2"
    workflow_analytics.update_view_table(task_id)

    with EngineManager.get_session() as session:
        # Ensure the task name and version were updated
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.task_name == "updated_task"
        assert task_execution.task_version == "v2"

    # Simulate the case where end_time is updated
    end_time = datetime.now()
    workflow_analytics.tasks[task_id]["end_time"] = end_time
    workflow_analytics.update_view_table(task_id)

    with EngineManager.get_session() as session:
        # Ensure the end_time was updated
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.end_time == end_time

    # Simulate error_type being added
    workflow_analytics.tasks[task_id]["error_type"] = "TaskError"
    workflow_analytics.update_view_table(task_id)

    with EngineManager.get_session() as session:
        # Ensure the error_type was updated
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id).first()
        assert task_execution is not None
        assert task_execution.error_type == "TaskError"

    # no-op
    task_id2 = uuid.uuid4()
    workflow_analytics.update_view_table(task_id2)
    with EngineManager.get_session() as session:
        # Ensure the end_time was updated
        task_execution: TaskExecution = session.query(
            TaskExecution).filter_by(task_id=task_id2).first()
        assert task_execution is None


    # rollback/integrityerror
    with caplog.at_level("WARNING"):
        workflow_analytics.tasks[task_id]["status"] = None
        with pytest.raises(IntegrityError, match="NOT NULL constraint failed"):
            workflow_analytics.update_view_table(task_id)

    assert "Database operation failed after" in caplog.text


def test_wfanalytics_get_task_counts_with_filters(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # GIVEN task data added to workflow_analytics.tasks for different users and groups
    workflow_id_1 = workflow_tracker.initiate_workflow(
        "Test Workflow 1", "Test Description 1", user=1, group=2)
    task_id1 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    task_id2 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})

    workflow_id_2 = workflow_tracker.initiate_workflow(
        "Test Workflow 2", "Test Description 2", user=2, group=2)
    task_id3 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task2", "v1", {"foo": "bar"}, {"bar": "baz"})

    workflow_id_3 = workflow_tracker.initiate_workflow(
        "Test Workflow 3", "Test Description 3", user=1, group=3)
    task_id4 = workflow_tracker.add_task_to_workflow(
        workflow_id_3, "task3", "v1", {"foo": "bar"}, {"bar": "baz"})

    workflow_analytics.update_view_table(task_id1)
    workflow_analytics.update_view_table(task_id2)
    workflow_analytics.update_view_table(task_id3)
    workflow_analytics.update_view_table(task_id4)

    # WHEN calling get_task_counts without filters (should return counts for all tasks)
    result = workflow_analytics.get_task_counts()

    # THEN we should get the correct counts
    expected_result = {
        ("task1", "v1"): 2,  # Two tasks for workflow 1
        ("task2", "v1"): 1,  # One task for workflow 2
        ("task3", "v1"): 1   # One task for workflow 3
    }
    assert result == expected_result

    # WHEN calling get_task_counts filtered by user=1
    result_user_1 = workflow_analytics.get_task_counts(user=1)

    # THEN we should get the counts for tasks belonging to user 1 only
    expected_result_user_1 = {
        ("task1", "v1"): 2,  # Two tasks for user 1 (workflow 1)
        ("task3", "v1"): 1   # One task for user 1 (workflow 3)
    }
    assert result_user_1 == expected_result_user_1

    # WHEN calling get_task_counts filtered by group=2
    result_group_2 = workflow_analytics.get_task_counts(group=2)

    # THEN we should get the counts for tasks belonging to group 2 only
    expected_result_group_2 = {
        ("task1", "v1"): 2,  # Two tasks for group 2 (workflow 1)
        ("task2", "v1"): 1   # One task for group 2 (workflow 2)
    }
    assert result_group_2 == expected_result_group_2

    # WHEN calling get_task_counts filtered by both user=1 and group=2
    result_user_1_group_2 = workflow_analytics.get_task_counts(user=1, group=2)

    # THEN we should get the counts for tasks belonging to both user 1 and group 2 (workflow 1)
    expected_result_user_1_group_2 = {
        ("task1", "v1"): 2  # Two tasks for user 1 and group 2 (workflow 1)
    }
    assert result_user_1_group_2 == expected_result_user_1_group_2



def test_wfanalytics_get_average_task_duration(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # GIVEN task data added to workflow_analytics.tasks with start and end times
    workflow_id = workflow_tracker.initiate_workflow(
        "Test Workflow", "Test Description", user=1, group=2)

    # Simulating task creation with durations
    task_id_1 = workflow_tracker.add_task_to_workflow(
        workflow_id, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_1]["start_time"] = datetime(
        2023, 8, 1, 12, 0, 0)
    workflow_analytics.tasks[task_id_1]["end_time"] = datetime(
        2023, 8, 1, 12, 30, 0)  # 30 mins duration

    task_id_2 = workflow_tracker.add_task_to_workflow(
        workflow_id, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_2]["start_time"] = datetime(
        2023, 8, 1, 13, 0, 0)
    workflow_analytics.tasks[task_id_2]["end_time"] = datetime(
        2023, 8, 1, 13, 45, 0)  # 45 mins duration

    task_id_3 = workflow_tracker.add_task_to_workflow(
        workflow_id, "task2", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_3]["start_time"] = datetime(
        2023, 8, 1, 14, 0, 0)
    workflow_analytics.tasks[task_id_3]["end_time"] = datetime(
        2023, 8, 1, 14, 20, 0)  # 20 mins duration

    # Manually update the view table with the tasks' details
    workflow_analytics.update_view_table(task_id_1)
    workflow_analytics.update_view_table(task_id_2)
    workflow_analytics.update_view_table(task_id_3)

    # WHEN calling get_average_task_duration
    result = workflow_analytics.get_average_task_duration()

    # THEN we should get the correct average durations
    expected_result = {
        # Average of 30 and 45 minutes, converted to seconds
        ("task1", "v1"): (30 * 60 + 45 * 60) / 2,
        ("task2", "v1"): 20 * 60  # 20 minutes in seconds
    }
    assert result == expected_result


def test_wfanalytics_get_average_task_duration_with_filters(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # GIVEN task data added to workflow_analytics.tasks with start and end times for different users and groups
    workflow_id_1 = workflow_tracker.initiate_workflow(
        "Test Workflow 1", "Test Description", user=1, group=2)

    workflow_id_2 = workflow_tracker.initiate_workflow(
        "Test Workflow 2", "Test Description", user=3, group=4)

    # Simulating task creation with durations for user 1, group 2
    task_id_1 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_1]["start_time"] = datetime(
        2023, 8, 1, 12, 0, 0)
    workflow_analytics.tasks[task_id_1]["end_time"] = datetime(
        2023, 8, 1, 12, 30, 0)  # 30 mins duration

    task_id_2 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_2]["start_time"] = datetime(
        2023, 8, 1, 13, 0, 0)
    workflow_analytics.tasks[task_id_2]["end_time"] = datetime(
        2023, 8, 1, 13, 45, 0)  # 45 mins duration

    # Simulating task creation with durations for user 3, group 4
    task_id_3 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_3]["start_time"] = datetime(
        2023, 8, 1, 14, 0, 0)
    workflow_analytics.tasks[task_id_3]["end_time"] = datetime(
        2023, 8, 1, 14, 30, 0)  # 30 mins duration

    task_id_4 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task2", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_4]["start_time"] = datetime(
        2023, 8, 1, 15, 0, 0)
    workflow_analytics.tasks[task_id_4]["end_time"] = datetime(
        2023, 8, 1, 15, 20, 0)  # 20 mins duration

    # Manually update the view table with the tasks' details
    workflow_analytics.update_view_table(task_id_1)
    workflow_analytics.update_view_table(task_id_2)
    workflow_analytics.update_view_table(task_id_3)
    workflow_analytics.update_view_table(task_id_4)

    # WHEN calling get_average_task_duration without filters
    result_all = workflow_analytics.get_average_task_duration()

    # THEN we should get the correct average durations for all tasks
    expected_result_all = {
        # Average of 30, 45, and 30 minutes
        ("task1", "v1"): (30 * 60 + 45 * 60 + 30 * 60) / 3,
        ("task2", "v1"): 20 * 60  # 20 minutes in seconds
    }
    assert result_all == expected_result_all

    # WHEN calling get_average_task_duration filtered by user=1 (group=2 implicitly since user=1 only belongs to group=2)
    result_user_1 = workflow_analytics.get_average_task_duration(user=1)

    # THEN we should get the correct average durations for user 1's tasks
    expected_result_user_1 = {
        ("task1", "v1"): (30 * 60 + 45 * 60) / 2  # Average of 30 and 45 minutes
    }
    assert result_user_1 == expected_result_user_1

    # WHEN calling get_average_task_duration filtered by group=4 (tasks by user 3 in group 4)
    result_group_4 = workflow_analytics.get_average_task_duration(group=4)

    # THEN we should get the correct average durations for group 4's tasks
    expected_result_group_4 = {
        ("task1", "v1"): 30 * 60,  # 30 minutes
        ("task2", "v1"): 20 * 60   # 20 minutes
    }
    assert result_group_4 == expected_result_group_4

    # WHEN calling get_average_task_duration filtered by both user=3 and group=4
    result_user_3_group_4 = workflow_analytics.get_average_task_duration(
        user=3, group=4)

    # THEN we should get the correct average durations for user 3 in group 4
    expected_result_user_3_group_4 = {
        ("task1", "v1"): 30 * 60,  # 30 minutes
        ("task2", "v1"): 20 * 60   # 20 minutes
    }
    assert result_user_3_group_4 == expected_result_user_3_group_4


def test_wfanalytics_get_task_failures_with_filters(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # GIVEN task data added to workflow_analytics.tasks with failure reasons for different users and groups
    workflow_id_1 = workflow_tracker.initiate_workflow(
        "Test Workflow 1", "Test Description", user=1, group=2)

    workflow_id_2 = workflow_tracker.initiate_workflow(
        "Test Workflow 2", "Test Description", user=3, group=4)

    # Simulating task creation with failures for user 1, group 2
    task_id_1 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_1]["error_type"] = "ErrorA"

    task_id_2 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_2]["error_type"] = "ErrorB"

    # Simulating task creation with failures for user 3, group 4
    task_id_3 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_3]["error_type"] = "ErrorC"

    task_id_4 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task2", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_4]["error_type"] = "ErrorD"

    # Manually update the view table with the tasks' details
    workflow_analytics.update_view_table(task_id_1)
    workflow_analytics.update_view_table(task_id_2)
    workflow_analytics.update_view_table(task_id_3)
    workflow_analytics.update_view_table(task_id_4)

    # WHEN calling get_task_failures without filters
    result_all = workflow_analytics.get_task_failures()

    # THEN we should get the correct failures for all tasks
    expected_result_all = {
        ("task1", "v1"): ["ErrorA", "ErrorB", "ErrorC"],
        ("task2", "v1"): ["ErrorD"]
    }
    assert result_all == expected_result_all

    # WHEN calling get_task_failures filtered by user=1 (group=2 implicitly since user=1 only belongs to group=2)
    result_user_1 = workflow_analytics.get_task_failures(user=1)

    # THEN we should get the correct failures for user 1's tasks
    expected_result_user_1 = {
        ("task1", "v1"): ["ErrorA", "ErrorB"]
    }
    assert result_user_1 == expected_result_user_1

    # WHEN calling get_task_failures filtered by group=4 (tasks by user 3 in group 4)
    result_group_4 = workflow_analytics.get_task_failures(group=4)

    # THEN we should get the correct failures for group 4's tasks
    expected_result_group_4 = {
        ("task1", "v1"): ["ErrorC"],
        ("task2", "v1"): ["ErrorD"]
    }
    assert result_group_4 == expected_result_group_4

    # WHEN calling get_task_failures filtered by both user=3 and group=4
    result_user_3_group_4 = workflow_analytics.get_task_failures(user=3, group=4)

    # THEN we should get the correct failures for user 3 in group 4
    expected_result_user_3_group_4 = {
        ("task1", "v1"): ["ErrorC"],
        ("task2", "v1"): ["ErrorD"]
    }
    assert result_user_3_group_4 == expected_result_user_3_group_4


def test_wfanalytics_get_task_usage_over_time_with_filters(workflow_tracker_and_workflow_analytics):
    # GIVEN a WorkflowTracker event system and workflow analytics listener
    workflow_tracker: WorkflowTracker
    workflow_analytics: WorkflowAnalytics
    workflow_tracker, workflow_analytics = workflow_tracker_and_workflow_analytics

    # GIVEN task data added to workflow_analytics.tasks with specific execution times for different users and groups
    workflow_id_1 = workflow_tracker.initiate_workflow(
        "Test Workflow 1", "Test Description", user=1, group=2)
    workflow_id_2 = workflow_tracker.initiate_workflow(
        "Test Workflow 2", "Test Description", user=3, group=4)

    # Simulating task executions for task1 on different dates for user 1, group 2
    task_id_1 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_1]["start_time"] = datetime(2023, 8, 1, 12, 0, 0)

    task_id_2 = workflow_tracker.add_task_to_workflow(
        workflow_id_1, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_2]["start_time"] = datetime(2023, 8, 2, 13, 0, 0)

    # Simulating task executions for task1 on different dates for user 3, group 4
    task_id_3 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_3]["start_time"] = datetime(2023, 8, 2, 14, 0, 0)

    task_id_4 = workflow_tracker.add_task_to_workflow(
        workflow_id_2, "task1", "v1", {"foo": "bar"}, {"bar": "baz"})
    workflow_analytics.tasks[task_id_4]["start_time"] = datetime(2023, 8, 3, 15, 0, 0)

    # Manually update the view table with the tasks' details
    workflow_analytics.update_view_table(task_id_1)
    workflow_analytics.update_view_table(task_id_2)
    workflow_analytics.update_view_table(task_id_3)
    workflow_analytics.update_view_table(task_id_4)

    # WHEN calling get_task_usage_over_time without filters for task1
    result_all = workflow_analytics.get_task_usage_over_time(task_name="task1")

    # THEN we should get the correct usage counts over time for all users and groups
    expected_result_all = {
        str(datetime(2023, 8, 1).date()): 1,
        str(datetime(2023, 8, 2).date()): 2,
        str(datetime(2023, 8, 3).date()): 1
    }
    assert result_all == expected_result_all

    # WHEN calling get_task_usage_over_time filtered by user=1 (group=2 implicitly)
    result_user_1 = workflow_analytics.get_task_usage_over_time(task_name="task1", user=1)

    # THEN we should get the correct usage counts over time for user 1
    expected_result_user_1 = {
        str(datetime(2023, 8, 1).date()): 1,
        str(datetime(2023, 8, 2).date()): 1
    }
    assert result_user_1 == expected_result_user_1

    # WHEN calling get_task_usage_over_time filtered by group=4 (tasks by user 3 in group 4)
    result_group_4 = workflow_analytics.get_task_usage_over_time(task_name="task1", group=4)

    # THEN we should get the correct usage counts over time for group 4
    expected_result_group_4 = {
        str(datetime(2023, 8, 2).date()): 1,
        str(datetime(2023, 8, 3).date()): 1
    }
    assert result_group_4 == expected_result_group_4

    # WHEN calling get_task_usage_over_time filtered by both user=3 and group=4
    result_user_3_group_4 = workflow_analytics.get_task_usage_over_time(task_name="task1", user=3, group=4)

    # THEN we should get the correct usage counts over time for user 3 in group 4
    expected_result_user_3_group_4 = {
        str(datetime(2023, 8, 2).date()): 1,
        str(datetime(2023, 8, 3).date()): 1
    }
    assert result_user_3_group_4 == expected_result_user_3_group_4


# ================ Database Retry Mechanism Tests ================ #


class TestDatabaseRetryMechanism:
    """
    TDD Test Suite for Database Retry Mechanism

    These tests demonstrate the exact production scenario that occurred with workflow b048f0c5
    and verify that @retry_on_database_conflict decorators solve concurrent access conflicts.

    Test-Driven Development approach:
    1. Tests fail without retry decorators (proving the problem exists)
    2. Tests pass with retry decorators (proving the fix works)
    """

    def test_event_handlers_have_retry_protection(self, caplog):
        """
        GIVEN: Event handlers in WorkflowProgress class (one that properly uses retry mechanism)
        WHEN: Database unique constraint violations occur during update_view_table operations
        THEN: Handlers automatically retry and succeed due to @retry_on_database_conflict decorators
        """
        from biomero.views import WorkflowProgress
        from unittest.mock import patch, Mock, MagicMock
        import psycopg2.errors
        from sqlalchemy.exc import IntegrityError

        # GIVEN: WorkflowProgress handler instance and database conflict scenario
        handler_instance = WorkflowProgress()

        # Create realistic database constraint violation (production scenario)
        unique_violation = IntegrityError(
            statement="INSERT INTO workflowprogress_tracking ...",
            params=None,
            orig=psycopg2.errors.UniqueViolation('duplicate key value violates unique constraint "workflowprogress_tracking_pkey"')
        )

        # Setup required state for WorkflowProgress handler
        handler_instance.workflows = {"test-id-123": {
            "status": "RUNNING", 
            "progress": "50%",
            "user": "test_user",
            "group": "test_group",
            "name": "test_workflow",
            "task": "test_task",
            "start_time": "2025-12-16T10:00:00Z"
        }}
        handler_instance.tasks = {"some_task": {"workflow_id": "test-id-123", "task_name": "test_task"}}
        # Mock the _determine_main_task_name method
        handler_instance._determine_main_task_name = Mock(return_value="test_main_task")

        # WHEN: Database session encounters conflict then succeeds on retry
        with patch('biomero.views.EngineManager.get_session') as mock_get_session:
            # Mock session context manager
            mock_session = MagicMock()
            mock_session.__enter__ = Mock(return_value=mock_session)
            mock_session.__exit__ = Mock(return_value=None)
            mock_get_session.return_value = mock_session

            # Session operations fail once then succeed
            mock_session.merge.side_effect = [unique_violation, None]
            mock_session.commit.side_effect = [None, None]  # Always succeed

            caplog.clear()

            # Call update_view_table to test retry behavior  
            handler_instance.update_view_table("test-id-123")

            # THEN: Retry mechanism activates and eventually succeeds
            assert mock_session.merge.call_count == 2, f"Expected 2 merge calls (1 failure + 1 success), got {mock_session.merge.call_count}"

            # Verify retry logging occurred
            warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
            retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]
            assert len(retry_logs) == 1, f"Expected 1 retry log, got {len(retry_logs)}"

    def test_production_scenario_workflow_b048f0c5_constraint_violation(self, caplog):
        """
        GIVEN: The exact production error from workflow b048f0c5 (2025-12-16 13:17:16)
        WHEN: retry_on_database_conflict decorator handles this error
        THEN: Function retries once and succeeds, with proper logging
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors
        from sqlalchemy.exc import IntegrityError

        # GIVEN: Exact error from production logs (workflow b048f0c5)
        production_error = IntegrityError(
            statement='INSERT INTO workflowprogress_tracking (workflow_id, status) VALUES (?, ?)',
            params=('0bf47c07-7efc-41e7-b011-1fe69782fb06', 'CREATED'),
            orig=psycopg2.errors.UniqueViolation(
                'duplicate key value violates unique constraint "workflowprogress_tracking_pkey"\n'
                'DETAIL:  Key (workflow_id)=(0bf47c07-7efc-41e7-b011-1fe69782fb06) already exists.'
            )
        )

        # WHEN: Function decorated with retry_on_database_conflict fails once then succeeds
        mock_function = Mock()
        mock_function.side_effect = [production_error, "success"]

        decorated_function = retry_on_database_conflict(max_retries=3)(mock_function)

        caplog.clear()
        result = decorated_function()

        # THEN: Production scenario resolves with single retry
        assert mock_function.call_count == 2, "Should call function twice (initial + 1 retry)"
        assert result == "success", "Should return success after retry"

        # Verify exact production error details logged
        warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
        retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]

        assert len(retry_logs) == 1, "Should log exactly one retry attempt"
        assert "attempt 1/4:" in retry_logs[0], "Should show correct attempt number"
        assert "workflowprogress_tracking_pkey" in retry_logs[0], "Should log constraint name"
        assert "0bf47c07-7efc-41e7-b011-1fe69782fb06" in retry_logs[0], "Should log workflow ID"

    @pytest.mark.parametrize("max_retries,expected_calls", [(1, 2), (2, 3), (3, 4)])
    def test_retry_decorator_respects_max_retries_configuration(self, caplog, max_retries, expected_calls):
        """
        GIVEN: retry_on_database_conflict decorator with different max_retries values
        WHEN: Function consistently fails with database conflicts
        THEN: Decorator makes exactly (max_retries + 1) attempts then gives up
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors
        from sqlalchemy.exc import IntegrityError

        # GIVEN: Function that always fails with constraint violation
        persistent_error = IntegrityError(
            statement="INSERT INTO test_table ...",
            params=None,
            orig=psycopg2.errors.UniqueViolation('duplicate key value violates unique constraint "test_pkey"')
        )

        mock_function = Mock(side_effect=persistent_error)
        decorated_function = retry_on_database_conflict(max_retries=max_retries)(mock_function)

        caplog.clear()

        # WHEN: Function consistently fails beyond max retries
        with pytest.raises(IntegrityError):
            decorated_function()

        # THEN: Exact number of attempts and proper final failure logging
        assert mock_function.call_count == expected_calls, f"Should attempt {expected_calls} times"

        warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
        retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]
        error_logs = [record.message for record in caplog.records if record.levelname == "ERROR"]
        final_failure_logs = [msg for msg in error_logs if "Database operation failed after" in msg]

        assert len(retry_logs) == max_retries, f"Should log {max_retries} retry attempts"
        assert len(final_failure_logs) == 1, "Should log final failure"
        assert f"after {expected_calls} attempts" in final_failure_logs[0]

    def test_retry_logs_identify_an_error_without_message(self, caplog):
        """
        GIVEN: A conflict whose message is empty (eventsourcing raises its
            IntegrityError without arguments)
        WHEN: retry_on_database_conflict retries and finally gives up
        THEN: The retry and failure logs name the error type
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        from eventsourcing.persistence import IntegrityError

        mock_function = Mock(side_effect=IntegrityError())
        decorated_function = retry_on_database_conflict(
            max_retries=1, base_delay=0)(mock_function)

        with pytest.raises(IntegrityError):
            decorated_function()

        logs = [record.message for record in caplog.records
                if "Database conflict on attempt" in record.message
                or "Database operation failed after" in record.message]
        assert len(logs) == 2
        assert all("eventsourcing.persistence.IntegrityError" in log
                   for log in logs)

    def test_retry_decorator_fails_after_max_attempts_with_logs(self, caplog):
        """Test that retry decorator fails after max attempts and logs final failure."""
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors
        from sqlalchemy.exc import IntegrityError

        mock_function = Mock()

        # Create persistent unique constraint violation
        unique_violation = IntegrityError(
            statement="INSERT INTO workflowprogress_tracking ...",
            params=None,
            orig=psycopg2.errors.UniqueViolation('duplicate key value violates unique constraint "workflowprogress_tracking_pkey"')
        )

        # Configure mock to always fail
        mock_function.side_effect = unique_violation

        # Apply the retry decorator with 2 max retries
        decorated_function = retry_on_database_conflict(max_retries=2)(mock_function)

        caplog.clear()

        # Execute and expect the final exception
        with pytest.raises(IntegrityError) as exc_info:
            decorated_function()

        # Verify the function was called 3 times (2 retries + 1 original)
        assert mock_function.call_count == 3

        # Verify the final exception is the same type
        assert "workflowprogress_tracking_pkey" in str(exc_info.value)

        # Check log messages for all attempts
        log_messages = [record.message for record in caplog.records]
        warning_messages = [msg for msg in log_messages if "Database conflict on attempt" in msg]
        error_messages = [msg for msg in log_messages if "Database operation failed after" in msg]

        # Should have logged 2 retry attempts
        assert len(warning_messages) == 2
        assert "attempt 1/3:" in warning_messages[0]
        assert "attempt 2/3:" in warning_messages[1]

        # Should have logged final failure
        assert len(error_messages) == 1
        assert "Database operation failed after 3 attempts" in error_messages[0]

    def test_retry_decorator_does_not_retry_non_retryable_errors(self, caplog):
        """Test that retry decorator doesn't retry non-retryable errors like NOT NULL constraints."""
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        from sqlalchemy.exc import IntegrityError

        mock_function = Mock()

        # Create a non-retryable error (NULL constraint violation)
        null_violation = IntegrityError(
            statement="INSERT INTO workflowprogress_tracking ...",
            params=None,
            orig=Exception('null value in column "required_field" violates not-null constraint')
        )

        mock_function.side_effect = null_violation

        # Apply the retry decorator
        decorated_function = retry_on_database_conflict(max_retries=3)(mock_function)

        caplog.clear()

        # Execute and expect immediate failure
        with pytest.raises(IntegrityError):
            decorated_function()

        # Verify the function was called only once (no retries)
        assert mock_function.call_count == 1

        # Should not have any retry warning messages
        warning_messages = [record.message for record in caplog.records if "Database conflict on attempt" in record.message]
        assert len(warning_messages) == 0

    def test_eventsourcing_integrity_error_retry_mechanism(self, caplog):
        """
        GIVEN: EventSourcing IntegrityError (the production issue that killed threads)
        WHEN: Function decorated with @retry_on_database_conflict encounters this error
        THEN: EventSourcing error is caught and retried successfully (no more thread deaths)

        This test covers the specific production scenario from 2025-12-16 where:
        - Thread 24545 died with eventsourcing.persistence.IntegrityError
        - Error was: psycopg2.errors.UniqueViolation in jobprogress_tracking_pkey
        - Our enhanced retry decorator now catches EventSourcing exceptions
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors

        # Import the EventSourcing exceptions our decorator now handles
        try:
            from eventsourcing.persistence import IntegrityError as EventSourcingIntegrityError
        except ImportError:
            # For test environments without eventsourcing, create mock exception
            class EventSourcingIntegrityError(Exception):
                def __init__(self, message):
                    self.orig = None
                    super().__init__(message)

        # GIVEN: Production EventSourcing IntegrityError with psycopg2 underlying cause
        eventsourcing_error = EventSourcingIntegrityError(
            'duplicate key value violates unique constraint "jobprogress_tracking_pkey"'
        )
        # Add the underlying psycopg2 error as an attribute
        eventsourcing_error.orig = psycopg2.errors.UniqueViolation(
            'duplicate key value violates unique constraint "jobprogress_tracking_pkey"\n'
            'DETAIL: Key (job_id)=(b048f0c5-workflow-batch-1) already exists.'
        )

        # WHEN: Function encounters EventSourcing error then succeeds on retry
        mock_function = Mock()
        mock_function.side_effect = [eventsourcing_error, "success"]

        decorated_function = retry_on_database_conflict(max_retries=3)(mock_function)

        caplog.clear()
        result = decorated_function()

        # THEN: EventSourcing error is caught and function retries successfully
        assert mock_function.call_count == 2, "Should call function twice (initial + 1 retry)"
        assert result == "success", "Should return success after retry"

        # Verify EventSourcing error is properly logged
        warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
        retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]

        assert len(retry_logs) == 1, "Should log exactly one retry attempt"
        assert "attempt 1/4:" in retry_logs[0], "Should show correct attempt number"
        assert "jobprogress_tracking_pkey" in retry_logs[0], "Should log constraint name"

        # Ensure no ERROR logs (thread should not die)
        error_logs = [record.message for record in caplog.records if record.levelname == "ERROR"]
        failure_logs = [msg for msg in error_logs if "Database operation failed after" in msg]
        assert len(failure_logs) == 0, "Should not have final failure logs (operation succeeded)"

    def test_eventsourcing_operational_error_retry_mechanism(self, caplog):
        """
        GIVEN: EventSourcing OperationalError (another database conflict scenario)
        WHEN: Function decorated with @retry_on_database_conflict encounters this error
        THEN: OperationalError is caught and retried successfully

        This covers the OperationalError case from eventsourcing.persistence that we also handle.
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors

        # Import the EventSourcing exceptions our decorator now handles
        try:
            from eventsourcing.persistence import OperationalError as EventSourcingOperationalError
        except ImportError:
            # For test environments without eventsourcing, create mock exception  
            class EventSourcingOperationalError(Exception):
                def __init__(self, message):
                    self.orig = None
                    super().__init__(message)

        # GIVEN: EventSourcing OperationalError with database lock conflict
        eventsourcing_op_error = EventSourcingOperationalError('deadlock detected')
        # Add the underlying psycopg2 error as an attribute
        eventsourcing_op_error.orig = psycopg2.errors.OperationalError('deadlock detected')

        # WHEN: Function encounters EventSourcing OperationalError then succeeds on retry
        mock_function = Mock()
        mock_function.side_effect = [eventsourcing_op_error, "success"]

        decorated_function = retry_on_database_conflict(max_retries=3)(mock_function)

        caplog.clear()
        result = decorated_function()

        # THEN: OperationalError is caught and function retries successfully  
        assert mock_function.call_count == 2, "Should call function twice (initial + 1 retry)"
        assert result == "success", "Should return success after retry"

        # Verify OperationalError is properly logged
        warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
        retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]

        assert len(retry_logs) == 1, "Should log exactly one retry attempt"
        assert "deadlock detected" in retry_logs[0], "Should log operational error details"

    def test_comprehensive_eventsourcing_exception_coverage(self, caplog):
        """
        GIVEN: All EventSourcing exception types our decorator should handle
        WHEN: Each type of exception occurs during database operations
        THEN: All are caught and retried properly (comprehensive regression test)

        This is our comprehensive regression test ensuring the enhanced retry decorator
        covers all EventSourcing scenarios that were causing production thread deaths.
        """
        from biomero.database import retry_on_database_conflict
        from unittest.mock import Mock
        import psycopg2.errors

        # Import EventSourcing exceptions or create mocks
        try:
            from eventsourcing.persistence import IntegrityError as ESIntegrityError
            from eventsourcing.persistence import OperationalError as ESOperationalError
        except ImportError:
            # Create mock exceptions for test environments
            class ESIntegrityError(Exception):
                def __init__(self, message):
                    self.orig = None
                    super().__init__(message)

            class ESOperationalError(Exception):
                def __init__(self, message):
                    self.orig = None
                    super().__init__(message)

        # GIVEN: All EventSourcing exception scenarios from production
        integrity_error = ESIntegrityError('unique constraint violation')
        integrity_error.orig = psycopg2.errors.UniqueViolation('duplicate key')

        operational_error = ESOperationalError('database deadlock detected')
        operational_error.orig = psycopg2.errors.OperationalError('deadlock detected')

        test_cases = [
            {
                "name": "EventSourcing IntegrityError",
                "exception": integrity_error,
                "expected_log_content": "unique constraint violation"
            },
            {
                "name": "EventSourcing OperationalError",  
                "exception": operational_error,
                "expected_log_content": "database deadlock detected"
            }
        ]

        # WHEN/THEN: Each exception type is handled properly
        for test_case in test_cases:
            mock_function = Mock()
            mock_function.side_effect = [test_case["exception"], f"success_{test_case['name']}"]

            decorated_function = retry_on_database_conflict(max_retries=3)(mock_function)

            caplog.clear()
            result = decorated_function()

            # Verify successful retry for each exception type
            assert mock_function.call_count == 2, f"{test_case['name']}: Should retry once and succeed"
            assert result == f"success_{test_case['name']}", f"{test_case['name']}: Should return success"

            # Verify proper logging
            warning_logs = [record.message for record in caplog.records if record.levelname == "WARNING"]
            retry_logs = [msg for msg in warning_logs if "Database conflict on attempt" in msg]

            assert len(retry_logs) == 1, f"{test_case['name']}: Should log retry attempt"
            assert test_case["expected_log_content"] in retry_logs[0], f"{test_case['name']}: Should log exception details"

            # Reset for next test case
            mock_function.reset_mock()



# ---------------- Projections resolve from the tracker ---------------- #

def test_analytics_owner_does_not_depend_on_the_progress_projection(
        workflow_tracker_and_workflow_analytics):
    """User and group come from the tracker, not from another projection's table."""
    tracker, analytics = workflow_tracker_and_workflow_analytics
    workflow_id = tracker.initiate_workflow('wf', '', user=7, group=8)
    task_id = tracker.add_task_to_workflow(workflow_id, 'task', 'v1', {}, {})
    with EngineManager.get_session() as session:
        session.query(TaskExecution).filter_by(task_id=task_id).delete()
        session.commit()
        assert session.query(WorkflowProgressView).count() == 0
    analytics.workflows.clear()
    analytics.tasks.clear()
    with patch('biomero.views.tracker_repository',
               return_value=tracker.repository):
        analytics.update_view_table(task_id)
    with EngineManager.get_session() as session:
        row = session.query(TaskExecution).filter_by(task_id=task_id).one()
        assert (row.user_id, row.group_id) == (7, 8)


def test_analytics_warns_when_the_workflow_owner_is_unknown(
        workflow_tracker_and_workflow_analytics, caplog):
    tracker, analytics = workflow_tracker_and_workflow_analytics
    unknown_workflow = uuid.uuid4()
    task_id = uuid.uuid4()
    analytics.tasks[task_id] = {
        'wf_id': unknown_workflow, 'task_name': 'task', 'task_version': 'v1',
        'start_time': datetime.now(timezone.utc), 'status': 'CREATED'}
    with patch('biomero.views.tracker_repository',
               return_value=tracker.repository):
        with caplog.at_level('WARNING', logger='biomero.views'):
            analytics.update_view_table(task_id)
    assert (f'Owner of workflow {unknown_workflow} unknown; task {task_id} '
            f'is stored without user/group') in caplog.text


@pytest.mark.parametrize('projection_class', [
    JobAccounting, WorkflowProgress, WorkflowAnalytics])
def test_missing_aggregate_is_a_warning_not_an_exception(
        workflow_tracker, projection_class, caplog):
    projection = projection_class()
    missing = uuid.uuid4()
    with patch('biomero.views.tracker_repository',
               return_value=workflow_tracker.repository):
        with caplog.at_level('WARNING', logger='biomero.views'):
            assert projection.resolve_task(missing) is None
    assert f'Task {missing} not found in the workflow tracker' in caplog.text


@pytest.mark.parametrize('projection_class', [
    JobAccounting, WorkflowProgress, WorkflowAnalytics])
def test_failing_tracker_lookup_is_not_swallowed(projection_class):
    projection = projection_class()
    broken = SimpleNamespace(get=unittest.mock.Mock(
        side_effect=RuntimeError('database down')))
    with patch('biomero.views.tracker_repository', return_value=broken):
        with pytest.raises(RuntimeError, match='database down'):
            projection.resolve_task(uuid.uuid4())


# ---------------- Workflow phase of a started/updated task ---------------- #

@pytest.mark.parametrize('task_name, status, expected', [
    ('_SLURM_Image_Transfer.py', None, (wfs.TRANSFERRING, '5%')),
    ('_SLURM_Image_Transfer.py', 'RUNNING', (wfs.TRANSFERRING, '5%')),
    ('convert_x', None, (wfs.CONVERTING, '25%')),
    ('SLURM_Remote_Conversion.py', None, (wfs.CONVERTING, '25%')),
    ('SLURM_Remote_Conversion.py', 'RUNNING', (wfs.CONVERTING, '25%')),
    ('SLURM_Get_Results.py', None, (wfs.RETRIEVING, '90%')),
    ('SLURM_Get_Results.py', wfs.POSTPROCESSING, (wfs.POSTPROCESSING, '95%')),
    ('SLURM_Import_Results.py', None, (wfs.IMPORTING, '90%')),
    ('SLURM_Import_Results.py', wfs.IMPORTED, (wfs.IMPORTED, '90%')),
    ('SLURM_Import_Results.py', wfs.POSTPROCESSING, (wfs.POSTPROCESSING, '95%')),
    ('SLURM_Run_Workflow.py', 'ANYTHING', (wfs.RUNNING, '50%')),
    ('SLURM_Run_Workflow_Batched.py', None, (wfs.RUNNING, '50%')),
    ('cellpose', None, (wfs.JOB_STATUS + wfs.RUNNING, '50%')),
    ('cellpose', 'PENDING', (wfs.JOB_STATUS + 'PENDING', '50%')),
])
def test_workflow_phase_for_task(task_name, status, expected):
    from biomero.views import workflow_phase_for
    assert workflow_phase_for(task_name, status) == expected


def test_workflow_phase_interpolates_task_progress_for_user_tasks_only():
    from biomero.views import workflow_phase_for
    assert workflow_phase_for('cellpose', 'RUNNING', '50%') == (
        wfs.JOB_STATUS + 'RUNNING', '70.0%')
    assert workflow_phase_for('SLURM_Get_Results.py', None, '50%')[1] == '90%'


def test_task_started_and_status_update_agree_on_the_phase(
        workflow_tracker_and_workflow_progress):
    tracker, progress = workflow_tracker_and_workflow_progress
    workflow_id = tracker.initiate_workflow('wf', '', user=1, group=2)
    task_id = tracker.add_task_to_workflow(
        workflow_id, 'SLURM_Remote_Conversion.py', 'v1', {}, {})
    tracker.start_task(task_id)
    after_start = (progress.workflows[workflow_id]['status'],
                   progress.workflows[workflow_id]['progress'])
    tracker.update_task_status(task_id, 'RUNNING')
    after_status = (progress.workflows[workflow_id]['status'],
                    progress.workflows[workflow_id]['progress'])
    assert after_start == after_status == (wfs.CONVERTING, '25%')


# ---------------- Review follow-ups: lookups, guards, exports ---------------- #

def _broken_repository():
    """A repository failing as the real one does: eventsourcing's
    OperationalError wrapping the database driver's."""
    import eventsourcing.persistence as persistence
    from sqlalchemy.exc import OperationalError
    return SimpleNamespace(get=unittest.mock.Mock(
        side_effect=persistence.OperationalError(
            OperationalError("SELECT", {}, Exception("locked")))))


def test_owner_lookup_survives_a_database_outage_with_a_warning(caplog):
    """The producer's save() must not raise after its event is stored."""
    from biomero.views import resolve_workflow_owner
    workflow_id = uuid.uuid4()
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        with caplog.at_level("WARNING", logger="biomero.views"):
            assert resolve_workflow_owner({}, workflow_id) is None
    record = next(r for r in caplog.records if "could not be read" in r.message)
    assert str(workflow_id) in record.message
    assert record.exc_info is not None and record.levelname == "WARNING"


@pytest.mark.parametrize("projection_class", [
    JobAccounting, WorkflowProgress, WorkflowAnalytics])
def test_task_lookup_survives_a_database_outage_in_every_projection(
        projection_class):
    projection = projection_class()
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        assert projection.resolve_task(uuid.uuid4()) is None


def test_main_task_name_falls_back_when_the_tracker_cannot_be_read(
        workflow_tracker_and_workflow_progress):
    tracker, progress = workflow_tracker_and_workflow_progress
    workflow_id = tracker.initiate_workflow("wf", "", user=1, group=2)
    progress.tasks.clear()
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        name = progress._determine_main_task_name(workflow_id)
    assert name is None

    # A user task as current task is still a usable name; infrastructure is not.
    progress.workflows[workflow_id]["task"] = "cellpose"
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        assert progress._determine_main_task_name(workflow_id) == "cellpose"
    progress.workflows[workflow_id]["task"] = "CONVERT_ZARR_TO_TIFF"
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        assert progress._determine_main_task_name(workflow_id) is None


def _prepare_view_write(projection):
    """Give a projection one pending view row; return its update call."""
    if isinstance(projection, JobAccounting):
        return lambda: projection.update_view_table(7, 1, 2, uuid.uuid4())
    if isinstance(projection, JobProgress):
        projection.job_status[7] = {"status": "RUNNING", "progress": "5%"}
        return lambda: projection.update_view_table(7)
    if isinstance(projection, WorkflowProgress):
        workflow_id = uuid.uuid4()
        projection.workflows[workflow_id] = {
            "status": "RUNNING", "progress": "5%", "user": 1, "group": 2,
            "name": "wf", "task": "t", "start_time": datetime.now()}
        projection.tasks[uuid.uuid4()] = {
            "task_name": "t", "workflow_id": workflow_id}
        return lambda: projection.update_view_table(workflow_id)
    task_id = uuid.uuid4()
    projection.tasks[task_id] = {
        "task_name": "t", "task_version": "v1", "status": "RUNNING",
        "start_time": datetime.now()}
    return lambda: projection.update_view_table(task_id)


@pytest.mark.parametrize("projection_class", [
    JobAccounting, JobProgress, WorkflowProgress, WorkflowAnalytics])
def test_view_table_writes_are_really_retried_on_a_conflict(
        projection_class):
    """A unique-violation on the write is retried, then succeeds, in every
    projection (the retry is on the method that runs)."""
    projection = projection_class()
    write = _prepare_view_write(projection)
    session = EngineManager.get_session()
    real_commit = type(session).commit
    commits = []

    def flaky_commit(self, *args, **kwargs):
        commits.append(1)
        if len(commits) == 1:
            raise IntegrityError(
                "COMMIT", {}, Exception("unique constraint violated"))
        return real_commit(self, *args, **kwargs)

    with patch("biomero.database.time.sleep"), \
            patch.object(type(session), "commit", flaky_commit):
        write()
    assert len(commits) == 2


@pytest.mark.parametrize("projection_class", [
    JobAccounting, JobProgress, WorkflowProgress, WorkflowAnalytics])
def test_an_exhausted_conflict_propagates_after_the_retries(
        projection_class):
    projection = projection_class()
    write = _prepare_view_write(projection)
    session = EngineManager.get_session()
    attempts = []

    def always_conflict(self, *args, **kwargs):
        attempts.append(1)
        raise IntegrityError("COMMIT", {}, Exception("unique constraint"))

    with patch("biomero.database.time.sleep"), \
            patch.object(type(session), "commit", always_conflict):
        with pytest.raises(IntegrityError):
            write()
    assert len(attempts) == DATABASE_CONFLICT_MAX_RETRIES + 1


def test_event_handlers_commit_the_shared_session_after_the_event():
    from biomero.views import commit_after_event
    calls = []

    @commit_after_event
    def handler(self, domain_event, process_event):
        calls.append("handled")
        if domain_event == "early":
            return

    for event_name in ("early", "late"):
        calls.clear()
        with patch("biomero.views.EngineManager.commit",
                   side_effect=lambda: calls.append("commit")):
            handler(None, event_name, None)
        assert calls == ["handled", "commit"]
    assert handler.__name__ == "handler"


def test_every_projection_handler_commits_after_its_event():
    """Each delivered event is committed by every projection that handles it
    (counted on the views' own EngineManager, not the tracker's commits)."""
    from eventsourcing.utils import resolve_topic
    projections = (JobAccounting, JobProgress, WorkflowProgress,
                   WorkflowAnalytics)
    system = System(pipes=[[WorkflowTracker, cls] for cls in projections])
    runner = SingleThreadedRunner(system)
    runner.start()
    try:
        tracker = runner.get(WorkflowTracker)
        handled = [set(cls.__dict__["policy"].dispatcher.registry)
                   for cls in projections]
        spy = unittest.mock.Mock(wraps=EngineManager)
        deliveries = {"expected": 0}
        position = {"next": 1}

        def step(action):
            """Run a tracker action; return its result and the commits the
            views made for the events it produced."""
            commits_before = spy.commit.call_count
            result = action()
            for notification in tracker.notification_log.select(
                    start=position["next"], limit=10):
                event_class = resolve_topic(notification.topic)
                deliveries["expected"] += sum(
                    event_class in registry for registry in handled)
                position["next"] = notification.id + 1
            return result, spy.commit.call_count - commits_before

        with patch("biomero.views.EngineManager", spy):
            commits = []
            workflow_id, count = step(
                lambda: tracker.initiate_workflow("wf", "", 1, 2))
            commits.append(count)
            task_id, count = step(lambda: tracker.add_task_to_workflow(
                workflow_id, "analysis", "v1", {}, {}))
            commits.append(count)
            for action in (lambda: tracker.start_task(task_id),
                           lambda: tracker.update_task_status(
                               task_id, "RUNNING"),
                           lambda: tracker.update_task_progress(
                               task_id, "30%"),
                           lambda: tracker.add_job_id(task_id, 11),
                           lambda: tracker.complete_task(task_id, "{}"),
                           lambda: tracker.complete_workflow(workflow_id)):
                commits.append(step(action)[1])
        assert all(count > 0 for count in commits), commits
        assert sum(commits) >= deliveries["expected"] > 0
    finally:
        runner.stop()


def test_remote_shallower_events_are_ignored(
        workflow_tracker_and_workflow_progress):
    from biomero.constants import REMOTE_SHALLOWER_TASK_NAME
    _, progress = workflow_tracker_and_workflow_progress
    helper = {"task_name": REMOTE_SHALLOWER_TASK_NAME}
    assert progress.skip_remote_shallower(uuid.uuid4(), helper, "X")
    assert not progress.skip_remote_shallower(
        uuid.uuid4(), {"task_name": "analysis"}, "X")
    assert not progress.skip_remote_shallower(uuid.uuid4(), None, "X")


def test_launcher_rule_needs_the_script_name_and_the_marker():
    from biomero import constants
    from biomero.eventsourcing import is_launcher_task
    marked = {constants.LAUNCHER_MARKER: "2.9.0"}
    for name in constants.LAUNCHER_TASK_NAMES:
        assert is_launcher_task(SimpleNamespace(task_name=name, params=marked))
        assert not is_launcher_task(SimpleNamespace(task_name=name, params={}))
        assert not is_launcher_task(SimpleNamespace(task_name=name, params=None))
    assert not is_launcher_task(
        SimpleNamespace(task_name="analysis", params=marked))


def test_import_biomero_exports_the_projections_but_not_their_helpers():
    import biomero
    import biomero.views as views
    for name in ("JobAccounting", "JobProgress", "WorkflowProgress",
                 "WorkflowAnalytics"):
        assert getattr(biomero, name) is getattr(views, name)
    for name in ("get_tracker_aggregate", "resolve_workflow_owner",
                 "first_user_task_name", "PROGRESS_RUNNING"):
        assert name in dir(views)
        assert name not in views.__all__
        assert not hasattr(biomero, name)


def test_commit_and_rollback_without_a_session_do_nothing(caplog):
    EngineManager.close_engine()
    with caplog.at_level("DEBUG", logger="biomero.database"):
        EngineManager.commit()
        EngineManager.rollback()
    assert "No database session to commit" in caplog.text
    assert "No database session to roll back" in caplog.text


def test_failed_commit_rolls_back_and_raises_without_logging_a_warning(caplog):
    session = unittest.mock.Mock()
    session.commit.side_effect = RuntimeError("boom")
    with patch.object(EngineManager, "_session", session):
        with caplog.at_level("WARNING", logger="biomero.database"):
            with pytest.raises(RuntimeError, match="boom"):
                EngineManager.commit()
    session.rollback.assert_called_once_with()
    assert caplog.text == ""


def test_failed_rollback_removes_the_session_and_raises_without_logging(caplog):
    session = unittest.mock.Mock()
    session.rollback.side_effect = RuntimeError("stuck")
    with patch.object(EngineManager, "_session", session):
        with caplog.at_level("WARNING", logger="biomero.database"):
            with pytest.raises(RuntimeError, match="stuck"):
                EngineManager.rollback()
    session.remove.assert_called_once_with()
    assert caplog.text == ""


def test_stored_event_topics_of_the_aggregates_are_unchanged():
    """Event classes are persisted by topic; renaming a method must not
    change them."""
    from eventsourcing.utils import get_topic
    from biomero.eventsourcing import WorkflowRun
    assert get_topic(WorkflowRun.CanonicalInputsRecorded) == (
        "biomero.eventsourcing:WorkflowRun.CanonicalInputsRecorded")
    assert get_topic(Task.StorageProvenanceRecorded) == (
        "biomero.eventsourcing:Task.StorageProvenanceRecorded")


def test_producer_save_survives_a_cold_listener_lookup_outage(
        workflow_tracker_and_workflow_progress, caplog):
    """The event is stored; the projection's failed lookup must not make the
    producer's save() raise (a retry would duplicate the work)."""
    tracker, progress = workflow_tracker_and_workflow_progress
    workflow_id = tracker.initiate_workflow("wf", "", user=1, group=2)
    task_id = tracker.add_task_to_workflow(workflow_id, "task", "v1", {}, {})
    progress.tasks.clear()
    progress.workflows.clear()
    with patch("biomero.views.tracker_repository",
               return_value=_broken_repository()):
        with caplog.at_level("WARNING", logger="biomero.views"):
            tracker.update_task_status(task_id, "RUNNING")
    assert "could not be read from the workflow tracker" in caplog.text
    assert tracker.repository.get(task_id).status == "RUNNING"


@pytest.mark.parametrize("projection_class", [WorkflowProgress, WorkflowAnalytics])
def test_view_table_lookups_survive_a_database_error(projection_class, caplog):
    from sqlalchemy.exc import OperationalError
    projection = projection_class()
    session = EngineManager.get_session()
    with patch.object(type(session), "query", side_effect=OperationalError(
            "SELECT", {}, Exception("server closed the connection"))):
        with caplog.at_level("WARNING", logger="biomero.views"):
            if projection_class is WorkflowProgress:
                assert projection.resolve_workflow(uuid.uuid4()) is None
            else:
                with patch("biomero.views.tracker_repository",
                           return_value=SimpleNamespace(get=lambda _id: SimpleNamespace(
                               workflow_id=None, task_name="t",
                               task_version="v", created_on=datetime.now(),
                               status=None, user=1, group=2))):
                    assert projection.resolve_task(uuid.uuid4()) is not None
    assert "could not be read from its view table" in caplog.text


def test_job_progress_resolves_a_job_registered_before_a_listener_restart(
        workflow_tracker_and_job_progress):
    """After a restart the listener has not seen JobIdAdded; later status and
    progress events must still reach biomero_job_progress_view."""
    from biomero.database import JobProgressView
    tracker, job_progress = workflow_tracker_and_job_progress
    workflow_id = tracker.initiate_workflow("wf", "", user=1, group=2)
    task_id = tracker.add_task_to_workflow(workflow_id, "task", "v1", {}, {})
    tracker.add_job_id(task_id, 4242)
    tracker.update_task_status(task_id, "RUNNING")
    tracker.update_task_progress(task_id, "40%")

    # Model the restarted listener: nothing in memory.
    job_progress.task_to_job.clear()
    job_progress.job_status.clear()
    with patch("biomero.views.tracker_repository",
               return_value=tracker.repository):
        tracker.update_task_status(task_id, "COMPLETED")

    with EngineManager.get_session() as session:
        row = session.query(JobProgressView).filter_by(
            slurm_job_id=4242).one()
        assert row.status == "COMPLETED"
        assert row.progress == "40%"  # kept from the stored row

    job_progress.task_to_job.clear()
    job_progress.job_status.clear()
    with patch("biomero.views.tracker_repository",
               return_value=tracker.repository):
        tracker.update_task_progress(task_id, "90%")
    with EngineManager.get_session() as session:
        row = session.query(JobProgressView).filter_by(
            slurm_job_id=4242).one()
        assert (row.status, row.progress) == ("COMPLETED", "90%")


def test_job_progress_ignores_events_of_a_task_without_a_job(
        workflow_tracker_and_job_progress, caplog):
    tracker, job_progress = workflow_tracker_and_job_progress
    workflow_id = tracker.initiate_workflow("wf", "", user=1, group=2)
    task_id = tracker.add_task_to_workflow(workflow_id, "task", "v1", {}, {})
    with patch("biomero.views.tracker_repository",
               return_value=tracker.repository):
        with caplog.at_level("DEBUG", logger="biomero.views"):
            tracker.update_task_status(task_id, "RUNNING")
    assert job_progress.job_status == {}
    assert f"Task {task_id} has no known job" in caplog.text


# ---------------- Dropped database connection ---------------- #

def _dropped_connection():
    """The error repository.get raises while the database is down."""
    import eventsourcing.persistence as persistence
    from sqlalchemy.exc import OperationalError
    return persistence.OperationalError(OperationalError(
        "SELECT", {}, Exception("server closed the connection unexpectedly"),
        connection_invalidated=True))


@pytest.fixture
def repository_get(monkeypatch):
    """Script what the tracker's repository.get returns or raises, in order."""
    def script(*results):
        get = unittest.mock.Mock(side_effect=results)
        monkeypatch.setattr(WorkflowTracker, "repository",
                            SimpleNamespace(get=get))
        return get
    return script


def test_the_cancel_check_retries_a_dropped_connection(
        workflow_tracker, repository_get, caplog):
    get = repository_get(_dropped_connection(), _dropped_connection(),
                         SimpleNamespace(cancel_requested=False))
    with (patch("biomero.database.time.sleep"),
          patch.object(EngineManager, "rollback") as rollback,
          caplog.at_level("WARNING", logger="biomero.database")):
        workflow_tracker.raise_if_cancel_requested(uuid.uuid4())
    assert get.call_count == 3
    assert rollback.call_count == 2
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 2


def test_the_claim_check_retries_a_dropped_connection(
        workflow_tracker, repository_get):
    repository_get(_dropped_connection(), SimpleNamespace(finished=True))
    with (patch("biomero.database.time.sleep"),
          patch.object(EngineManager, "rollback")):
        assert workflow_tracker.is_workflow_finished(uuid.uuid4()) is True


def test_the_cancel_lookup_retries_a_dropped_connection(
        workflow_tracker, repository_get):
    repository_get(_dropped_connection(),
                   SimpleNamespace(cancel_requested=True))
    with (patch("biomero.database.time.sleep"),
          patch.object(EngineManager, "rollback")):
        assert workflow_tracker.is_workflow_cancel_requested(
            uuid.uuid4()) is True


def test_the_cancel_check_still_raises_when_the_retries_are_spent(
        workflow_tracker, repository_get):
    import eventsourcing.persistence as persistence
    get = repository_get(
        *[_dropped_connection()] * (DATABASE_READ_MAX_RETRIES + 1))
    with (patch("biomero.database.time.sleep"),
          patch.object(EngineManager, "rollback")):
        with pytest.raises(persistence.OperationalError):
            workflow_tracker.raise_if_cancel_requested(uuid.uuid4())
    assert get.call_count == DATABASE_READ_MAX_RETRIES + 1


def test_the_cancel_check_still_reports_a_requested_cancel(
        workflow_tracker, repository_get):
    from biomero.eventsourcing import WorkflowCancelled
    repository_get(_dropped_connection(),
                   SimpleNamespace(cancel_requested=True, cancel_reason="user"))
    with (patch("biomero.database.time.sleep"),
          patch.object(EngineManager, "rollback")):
        with pytest.raises(WorkflowCancelled):
            workflow_tracker.raise_if_cancel_requested(uuid.uuid4())
