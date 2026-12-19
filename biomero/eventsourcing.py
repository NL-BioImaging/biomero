# -*- coding: utf-8 -*-
# Copyright 2024 Torec Luik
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
from eventsourcing.domain import Aggregate, event
from eventsourcing.application import (AggregateNotFoundError, Application,
                                       ProcessingEvent)
from eventsourcing.persistence import IntegrityError as EventStoreConflict
from eventsourcing.persistence import PersistenceError, Recording
from uuid import UUID, uuid4
from datetime import datetime, timezone
from typing import (Any, Dict, Iterator, List, Mapping, Optional, Sequence,
                    Union)
from copy import deepcopy
from fabric import Result
import logging
from sqlalchemy.exc import SQLAlchemyError
from biomero_schema.zarr import CanonicalInput, CanonicalInputManifest
from biomero import constants
from biomero.database import EngineManager, retry_on_database_conflict


# Create a logger for this module
logger = logging.getLogger(__name__)

# What `import biomero` exposes from this module (EngineManager is documented
# as importable from biomero).
__all__ = ["EngineManager", "NoOpWorkflowTracker", "ResultDict", "Task",
           "WorkflowCancelled", "WorkflowInterrupted", "WorkflowRun",
           "WorkflowTracker", "is_launcher_task"]

# -------------------- DOMAIN MODEL -------------------- #


class ResultDict(dict):
    """
    A dictionary subclass that stores details from a Fabric Result object.

    Args:
        result (Result): The Fabric result object.

    Attributes:
        command (str): The command that was executed.
        env (dict): The environment variables during the command execution.
        stdout (str): The standard output from the command.
        stderr (str): The standard error from the command.
    """
    def __init__(self, result: Result):
        super().__init__()
        self['command'] = result.command
        self['env'] = result.env
        self['stdout'] = result.stdout
        self['stderr'] = result.stderr


class WorkflowInterrupted(Exception):
    """Whoever runs a workflow must stop now, between its steps.

    Deliberately not an ``InterruptedError``: that is an ``OSError``, which
    ``except OSError`` handlers and the SSH recovery classifier would catch.
    Stage handlers let it pass; subclasses say why the run stopped.
    """


class WorkflowCancelled(WorkflowInterrupted):
    """A workflow was asked to cancel: stop, cancel its jobs, fail it."""


# When updating Aggregate classes, take care of versioning for compatibility:
# Bump class_version and define @staticmethod upcast_vX_vY(state)
# for Aggregate (and Event(s)!)
# @See https://eventsourcing.readthedocs.io/en/stable/topics/domain.html#versioning


class WorkflowRun(Aggregate):
    """
    Represents a workflow run as an aggregate in the domain model.

    Attributes:
        name (str): The name of the workflow.
        description (str): A description of the workflow.
        user (int): The ID of the user who initiated the workflow.
        group (int): The ID of the group associated with the workflow.
        tasks (list): A list of task UUIDs associated with the workflow.
        cancel_requested (bool): Whether someone asked to cancel the workflow.
        cancel_reason (str): Why, as given with that request.
        cancel_requested_by (int): ID of the user who asked; None for an
            internal request or one stored without it.
    """
    INITIAL_VERSION = 0

    class WorkflowInitiated(Aggregate.Created):
        """
        Event triggered when a new workflow is initiated.

        Attributes:
            name (str): The name of the workflow.
            description (str): A description of the workflow.
            user (int): The ID of the user who initiated the workflow.
            group (int): The group ID associated with the workflow.
        """
        name: str
        description: str
        user: int
        group: int

    @event(WorkflowInitiated)
    def __init__(self, name: str,
                 description: str,
                 user: int,
                 group: int):
        self.name = name
        self.description = description
        self.user = user
        self.group = group
        self.tasks = []
        self.canonical_inputs = []
        self.canonical_inputs_export_task_id = None
        self.cancel_requested = False
        self.cancel_reason = None
        self.cancel_requested_by = None
        self.finished = False
        # logger.debug(f"Initializing WorkflowRun: name={name}, description={description}, user={user}, group={group}")

    class TaskAdded(Aggregate.Event):
        """
        Event triggered when a task is added to the workflow.

        Attributes:
            task_id (UUID): The UUID of the task added to the workflow.
        """
        task_id: UUID

    @event(TaskAdded)
    def add_task(self, task_id: UUID):
        # logger.debug(f"Adding task to WorkflowRun: task_id={task_id}")
        self.tasks.append(task_id)

    class CanonicalInputsRecorded(Aggregate.Event):
        """Records the immutable canonical inputs used by an export task."""
        export_task_id: UUID
        canonical_inputs: List[Dict[str, Any]]

    @event(CanonicalInputsRecorded)
    def _canonical_inputs_recorded(
        self,
        export_task_id: UUID,
        canonical_inputs: List[Dict[str, Any]],
    ):
        self.canonical_inputs_export_task_id = export_task_id
        self.canonical_inputs = deepcopy(canonical_inputs)

    def record_canonical_inputs(
        self,
        export_task_id: UUID,
        canonical_inputs: List[Dict[str, Any]],
    ) -> bool:
        """Record the immutable canonical input snapshot of this workflow.

        Args:
            export_task_id: The export task of this workflow that used them.
            canonical_inputs: The wire form of the canonical inputs.

        Returns:
            True if the snapshot was recorded now, False if exactly this
            snapshot was already recorded (nothing to save).

        Raises:
            ValueError: If the export task is not a task of this workflow, or
                a different snapshot was already recorded.
        """
        if export_task_id not in self.tasks:
            raise ValueError(
                f"Export task {export_task_id} does not belong to workflow "
                f"{self.id}"
            )
        if self.canonical_inputs_export_task_id is not None:
            if (self.canonical_inputs_export_task_id == export_task_id
                    and self.canonical_inputs == canonical_inputs):
                return False
            raise ValueError(
                f"Workflow {self.id} already has an immutable canonical "
                "input snapshot"
            )
        self._canonical_inputs_recorded(export_task_id, canonical_inputs)
        return True

    class WorkflowStarted(Aggregate.Event):
        """
        Event triggered when the workflow starts.
        """
        pass

    @event(WorkflowStarted)
    def start_workflow(self):
        # logger.debug(f"Starting workflow: id={self.id}")
        pass

    class WorkflowCompleted(Aggregate.Event):
        """
        Event triggered when the workflow completes.
        """
        pass

    def complete_workflow(self) -> bool:
        """Complete the workflow, unless it already reached a final state.

        The refusal is not part of the events, so streams that already contain
        two final events still replay; only new transitions are refused.

        Returns:
            bool: False when the workflow was already final and nothing
                was recorded.
        """
        if self._refuse_second_final_state("complete"):
            return False
        self._complete()
        return True

    @event(WorkflowCompleted)
    def _complete(self):
        self.finished = True

    def _refuse_second_final_state(self, wanted: str) -> bool:
        if self.finished:
            logger.warning(f"[WFT] Workflow {self.id} is already final; "
                           f"refusing to {wanted} it again")
        return self.finished

    class CancelRequested(Aggregate.Event):
        """
        Event triggered when someone asks for the workflow to be cancelled.

        Attributes:
            reason (str): Why the workflow is cancelled, for the record.
            requester (Optional[int]): ID of the user who asked, when a user
                asked (see ``WorkflowTracker.request_workflow_cancel_for_user``);
                None for an internal request, and in events stored before
                the field existed.
        """
        reason: str
        requester: Optional[int] = None

    def may_be_cancelled_by(self, requester_id: int,
                            *, may_cancel_others: bool) -> bool:
        """
        Whether a user may cancel this workflow: its own user, or a requester
        the caller allows to cancel workflows of others.

        Args:
            requester_id (int): ID of the user, from the same user IDs as
                ``user``.
            may_cancel_others (bool): Whether the caller allows this requester
                to cancel workflows of other users. The caller decides who
                that is.

        Returns:
            bool: True when the user may cancel it.
        """
        return may_cancel_others or self.user == requester_id

    @event(CancelRequested)
    def request_cancel(self, reason: str, requester: Optional[int] = None):
        self.cancel_requested = True
        self.cancel_reason = reason
        self.cancel_requested_by = requester

    class WorkflowFailed(Aggregate.Event):
        """
        Event triggered when the workflow fails.

        Attributes:
            error_message (str): The error message indicating why the workflow failed.
        """
        error_message: str

    def fail_workflow(self, error_message: str) -> bool:
        """Fail the workflow, unless it already reached a final state.

        Returns:
            bool: False when the workflow was already final and nothing
                was recorded.
        """
        if self._refuse_second_final_state("fail"):
            return False
        self._fail(error_message)
        return True

    @event(WorkflowFailed)
    def _fail(self, error_message: str):
        self.finished = True


class Task(Aggregate):
    """
    Represents a task in a workflow as an aggregate in the domain model.

    Attributes:
        workflow_id (UUID): The UUID of the associated workflow.
        task_name (str): The name of the task.
        task_version (str): The version of the task.
        input_data (dict): Input data for the task.
        params (dict): Additional parameters for the task.
        job_ids (list): List of job IDs associated with the task.
        results (list): List of results from the task execution.
        result_message (str): Message related to the result of the task.
        status (str): The current status of the task.
        completed (bool): Whether the task was completed.
        failed (bool): Whether the task failed.
        claimed_by (str): The supervisor that holds the claim, for a launcher.
        claimed_at (datetime): When that claim was made or last renewed.
    """
    INITIAL_VERSION = 0

    class TaskCreated(Aggregate.Created):
        """
        Event triggered when a task is created.

        Attributes:
            workflow_id (UUID): The UUID of the associated workflow.
            task_name (str): The name of the task.
            task_version (str): The version of the task.
            input_data (dict): Input data for the task.
            params (dict): Additional parameters for the task.
        """
        workflow_id: UUID
        task_name: str
        task_version: str
        input_data: Dict[str, Any]
        params: Dict[str, Any]

    @event(TaskCreated)
    def __init__(self,
                 workflow_id: UUID,
                 task_name: str,
                 task_version: str,
                 input_data: Dict[str, Any],
                 params: Dict[str, Any]
                 ):
        self.workflow_id = workflow_id
        self.task_name = task_name
        self.task_version = task_version
        self.input_data = input_data
        self.params = params
        self.job_ids = []
        self.results = []
        self.result_message = None
        # Observed storage evidence per result target (see
        # record_storage_provenance). Streams that predate the event replay
        # their TaskCreated event through this __init__, so they get it empty.
        self.storage_provenance = {}
        self.status = None
        self.completed = False
        self.failed = False
        self.claimed_by = None
        self.claimed_at = None
        # Not logging on aggregates, they get reconstructed so much
        # logger.debug(f"Initializing Task: workflow_id={workflow_id}, task_name={task_name}, task_version={task_version}")

    class JobIdAdded(Aggregate.Event):
        """
        Event triggered when a job ID is added to the task.

        Attributes:
            job_id (str): The job ID added to the task.
        """
        job_id: str

    @event(JobIdAdded)
    def add_job_id(self, job_id):
        # logger.debug(f"Adding job_id to Task: task_id={self.id}, job_id={job_id}")
        self.job_ids.append(job_id)

    class StatusUpdated(Aggregate.Event):
        """
        Event triggered when the task's status is updated.

        Attributes:
            status (str): The updated status of the task.
        """
        status: str

    @event(StatusUpdated)
    def update_task_status(self, status):
        # logger.debug(f"Adding status to Task: task_id={self.id}, status={status}")
        self.status = status
    
    class LauncherClaimed(Aggregate.Event):
        """
        Event triggered when a supervisor claims (or renews its claim on) a
        launcher task.

        Attributes:
            owner (str): Identity of the supervisor that holds the claim.
            claimed_at (datetime): When the claim was made or last renewed.
        """
        owner: str
        claimed_at: datetime

    @event(LauncherClaimed)
    def claim_launcher(self, owner: str, claimed_at: datetime):
        self.claimed_by = owner
        self.claimed_at = claimed_at

    class LauncherReleased(Aggregate.Event):
        """Event triggered when a supervisor gives its claim up."""
        pass

    @event(LauncherReleased)
    def release_launcher(self):
        self.claimed_by = None
        self.claimed_at = None

    def is_claimed_by_other(self, owner: str, now: datetime,
                            lease_seconds: float) -> bool:
        """Whether someone else holds a claim that has not expired yet.

        Args:
            owner (str): The supervisor that wants to claim the task.
            now (datetime): The current time (timezone-aware).
            lease_seconds (float): How long a claim stays valid.

        Returns:
            bool: True when another owner's claim is still within its lease.
        """
        if self.claimed_by is None or self.claimed_by == owner:
            return False
        return (now - self.claimed_at).total_seconds() < lease_seconds

    class ProgressUpdated(Aggregate.Event):
        """
        Event triggered when the task's progress is updated.

        Attributes:
            progress (str): The updated progress of the task.
        """
        progress: str

    @event(ProgressUpdated)
    def update_task_progress(self, progress):
        # logger.debug(f"Adding progress to Task: task_id={self.id}, progress={progress}")
        self.progress = progress

    class ResultAdded(Aggregate.Event):
        """
        Event triggered when a result is added to the task.

        Attributes:
            result (ResultDict): The result dictionary added to the task.
        """
        result: ResultDict

    def add_result(self, result: Result):
        # logger.debug(f"Adding result to Task: task_id={self.id}, result={result}")
        result = ResultDict(result)
        self._add_result(result)

    @event(ResultAdded)
    def _add_result(self, result: ResultDict):
        # logger.debug(f"Adding result to Task results: task_id={self.id}, result={result}")
        self.results.append(result)

    class TaskStarted(Aggregate.Event):
        """
        Event triggered when the task starts.
        """
        pass

    @event('StorageProvenanceRecorded')
    def record_storage_provenance(self, target_key: str, evidence: dict):
        self.storage_provenance = dict(self.storage_provenance)
        self.storage_provenance[target_key] = deepcopy(evidence)

    @event(TaskStarted)
    def start_task(self):
        # logger.debug(f"Starting task: id={self.id}")
        pass

    class TaskCompleted(Aggregate.Event):
        """
        Event triggered when the task completes.

        Attributes:
            result (str): The result message of the task.
        """
        result: str

    @event(TaskCompleted)
    def complete_task(self, result: str):
        # logger.debug(f"Completing task: id={self.id}, result={result}")
        self.result_message = result
        self.completed = True

    class TaskFailed(Aggregate.Event):
        """
        Event triggered when the task fails.

        Attributes:
            error_message (str): The error message indicating why the task failed.
        """
        error_message: str

    @event(TaskFailed)
    def fail_task(self, error_message: str):
        # logger.debug(f"Failing task: id={self.id}, error_message={error_message}")
        self.result_message = error_message
        self.failed = True


def is_launcher_task(task) -> bool:
    """Whether a task is a launcher queued for a detached supervisor.

    Works on a Task aggregate and on a Task.TaskCreated event alike, so every
    reader (supervisor, views, metadata views) applies the same rule.

    Args:
        task: Anything with ``task_name`` and ``params``.

    Returns:
        bool: True for a launching script's task that carries the marker.
    """
    params = getattr(task, "params", None) or {}
    return (getattr(task, "task_name", None) in constants.LAUNCHER_TASK_NAMES
            and constants.LAUNCHER_MARKER in params)


# -------------------- APPLICATIONS -------------------- #

class NoOpWorkflowTracker:
    """
    A no-operation workflow tracker that makes all method calls no-op.

    All method calls to this class will return None and log the function name 
    and its parameters for debugging purposes.
    """
    def __getattr__(self, name):
        """
        Override attribute access to return a no-op function for undefined methods.

        Args:
            name (str): The name of the attribute or method being accessed.

        Returns:
            function: A no-op function that logs its name and arguments.
        """
        def no_op_function(*args, **kwargs):
            logger.debug(f"[No-op] Called function: {name} with args: {args}, kwargs: {kwargs}")
            return None

        return no_op_function


class WorkflowTracker(Application):
    """
    Application service class for managing workflow and task lifecycle operations.

    Methods:
        initiate_workflow: Creates a new workflow.
        add_task_to_workflow: Adds a new task to an existing workflow.
        start_workflow: Starts a workflow by its UUID.
        complete_workflow: Marks a workflow as completed.
        fail_workflow: Marks a workflow as failed with an error message.
        start_task: Starts a task by its UUID.
        complete_task: Marks a task as completed with a result message.
        fail_task: Marks a task as failed with an error message.
        add_job_id: Adds a job ID to a task.
        add_result: Adds a result to a task.
        update_task_status: Updates the status of a task.
        update_task_progress: Updates the progress of a task.
    """

    def _record(self, processing_event: ProcessingEvent) -> List[Recording]:
        """
        Records the events and commits them before the views run.

        ``save()`` records the events, then runs the views, which write
        through the same session. Committing here stores the events on their
        own, and releases the event store's table lock, before any view ran.
        A failed commit is rolled back and raised, so nothing is stored and
        the command can redo the whole operation.

        Args:
            processing_event (ProcessingEvent): The events ``save()``
                collected.

        Returns:
            list[Recording]: The recorded events.

        Raises:
            Exception: The database error of the failed commit, after the
                rollback.
        """
        recordings = super()._record(processing_event)
        EngineManager.commit()
        return recordings

    @staticmethod
    def _commit_view_updates() -> None:
        """
        Commits what the views left in the session after ``save()``, if it
        can.

        The events are already committed (see ``_record``), so a failure here
        is logged as a WARNING and not raised: raising would make the
        command's retry store its event again. The views miss what was rolled
        back until they are rebuilt.
        """
        try:
            EngineManager.commit()
        except (SQLAlchemyError, PersistenceError):
            logger.warning("[WFT] Could not commit the view updates after the "
                           "event was stored; the views miss them until they "
                           "are rebuilt", exc_info=True)

    def initiate_workflow(self,
                          name: str,
                          description: str,
                          user: int,
                          group: int) -> UUID:
        """
        Initiates a new workflow.

        Args:
            name (str): The name of the workflow.
            description (str): A description of the workflow.
            user (int): The ID of the user initiating the workflow.
            group (int): The group ID associated with the workflow.

        Returns:
            UUID: The UUID of the newly initiated workflow.
        """
        logger.debug(f"[WFT] Initiating workflow: name={name}, description={description}, user={user}, group={group}")
        # Allocate the id once, so that a retry returns the workflow an
        # earlier attempt already stored instead of creating a second one.
        workflow_id = uuid4()
        return self._save_initiated_workflow(
            workflow_id, name, description, user, group
        )

    @retry_on_database_conflict(
        max_retries=constants.DATABASE_CONFLICT_DEFAULT_RETRIES)
    def _save_initiated_workflow(self,
                                 workflow_id: UUID,
                                 name: str,
                                 description: str,
                                 user: int,
                                 group: int) -> UUID:
        """
        Stores the workflow under the given UUID, unless it is stored already.

        Idempotent for a given ``workflow_id``: when an earlier attempt's
        ``WorkflowInitiated`` was committed before a conflict, the retry
        reuses it. ``_record`` commits the event before the views run; a
        failed event commit is rolled back and raised, and the whole method
        is retried. The view updates are committed last with
        ``_commit_view_updates``, which logs a failure and does not raise,
        since the event is already stored.

        Args:
            workflow_id (UUID): The UUID allocated for the workflow.
            name (str): The name of the workflow.
            description (str): A description of the workflow.
            user (int): The ID of the user initiating the workflow.
            group (int): The group ID associated with the workflow.

        Returns:
            UUID: ``workflow_id``.
        """
        try:
            self.repository.get(workflow_id)
            logger.info(f"[WFT] Workflow {workflow_id} was stored by an "
                        f"earlier attempt; reusing it")
        except AggregateNotFoundError:
            workflow = WorkflowRun._create(
                WorkflowRun.WorkflowInitiated,
                id=workflow_id,
                name=name,
                description=description,
                user=user,
                group=group,
            )
            self.save(workflow)
        self._commit_view_updates()
        return workflow_id

    def add_task_to_workflow(self,
                             workflow_id: UUID,
                             task_name: str,
                             task_version: str,
                             input_data: Dict[str, Any],
                             kwargs: Dict[str, Any]
                             ) -> UUID:
        """
        Adds a task to the specified workflow.

        Args:
            workflow_id (UUID): The UUID of the workflow.
            task_name (str): The name of the task.
            task_version (str): The version of the task.
            input_data (dict): Input data for the task.
            kwargs (dict): Additional parameters for the task.

        Returns:
            UUID: The UUID of the newly added task.
        """
        logger.debug(f"[WFT] Adding task to workflow: "
                     f"workflow_id={workflow_id}, task_name={task_name}, "
                     f"task_version={task_version}")
        # Allocate the id once, so that a retry completes the task an earlier
        # attempt already stored instead of creating a second one.
        task_id = uuid4()
        return self._save_added_task(
            task_id, workflow_id, task_name, task_version, input_data, kwargs)

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def _save_added_task(self,
                         task_id: UUID,
                         workflow_id: UUID,
                         task_name: str,
                         task_version: str,
                         input_data: Dict[str, Any],
                         kwargs: Dict[str, Any]) -> UUID:
        """
        Stores the task under the given UUID and adds it to its workflow.

        Idempotent for a given ``task_id``: a task an earlier attempt stored
        is reused, and the workflow is only given ``TaskAdded`` when it does
        not list the task yet. ``_record`` commits each save's events before
        the views run; a failed event commit is rolled back and raised, and
        the whole method is retried. The view updates are committed last
        with ``_commit_view_updates``, which logs a failure and does not
        raise, since the events are already stored.

        Args:
            task_id (UUID): The UUID allocated for the task.
            workflow_id (UUID): The UUID of the workflow.
            task_name (str): The name of the task.
            task_version (str): The version of the task.
            input_data (dict): Input data for the task.
            kwargs (dict): Additional parameters for the task.

        Returns:
            UUID: ``task_id``.
        """
        try:
            self.repository.get(task_id)
            logger.info(f"[WFT] Task {task_id} was stored by an earlier "
                        f"attempt; reusing it")
        except AggregateNotFoundError:
            task = Task._create(
                Task.TaskCreated,
                id=task_id,
                workflow_id=workflow_id,
                task_name=task_name,
                task_version=task_version,
                input_data=input_data,
                params=kwargs,
            )
            self.save(task)
        workflow: WorkflowRun = self.repository.get(workflow_id)
        if task_id in workflow.tasks:
            logger.info(f"[WFT] Workflow {workflow_id} already lists task "
                        f"{task_id} from an earlier attempt")
        else:
            workflow.add_task(task_id)
            self.save(workflow)
        self._commit_view_updates()
        return task_id

    def add_launcher_task(self,
                          workflow_id: UUID,
                          task_name: str,
                          task_version: str,
                          input_data: Dict[str, Any],
                          kwargs: Dict[str, Any]
                          ) -> UUID:
        """
        Adds the launcher task that queues a workflow for a detached
        supervisor: an ordinary task of a launching script, marked as launcher.

        What goes into ``kwargs`` is up to the caller (the script knows what
        its run needs); this only adds the marker, with the script version as
        its value, to a copy of it.

        Args:
            workflow_id (UUID): The UUID of the workflow.
            task_name (str): The launching script, one of
                constants.LAUNCHER_TASK_NAMES.
            task_version (str): The version of the launching script.
            input_data (dict): Input data for the task.
            kwargs (dict): Everything the supervisor needs to run the workflow.

        Returns:
            UUID: The UUID of the launcher task.

        Raises:
            ValueError: If the task name is not a launching script.
        """
        if task_name not in constants.LAUNCHER_TASK_NAMES:
            raise ValueError(f"{task_name} cannot launch a detached run; "
                             f"expected one of {constants.LAUNCHER_TASK_NAMES}")
        launcher_params = {**kwargs, constants.LAUNCHER_MARKER: task_version}
        task_id = self.add_task_to_workflow(
            workflow_id, task_name, task_version, input_data, launcher_params)
        logger.info(f"[WFT] Queued workflow {workflow_id} for a detached "
                    f"supervisor (launcher task {task_id})")
        return task_id

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def record_canonical_inputs(
        self,
        workflow_id: UUID,
        export_task_id: UUID,
        canonical_inputs: Sequence[
            Union[CanonicalInput, Mapping[str, Any]]
        ],
    ) -> None:
        """Records the exact canonical input generations used by a workflow."""
        workflow: WorkflowRun = self.repository.get(workflow_id)
        manifest = CanonicalInputManifest(
            workflow_id=workflow_id,
            export_task_id=export_task_id,
            inputs=tuple(canonical_inputs),
        )
        wire_inputs = [item.to_dict() for item in manifest.inputs]
        if workflow.record_canonical_inputs(export_task_id, wire_inputs):
            self.save(workflow)
            self._commit_view_updates()

    def get_canonical_inputs(self, workflow_id: UUID) -> Dict[str, Any]:
        """Returns the canonical input snapshot recorded for a workflow."""
        workflow: WorkflowRun = self.repository.get(workflow_id)
        return {
            "export_task_id": workflow.canonical_inputs_export_task_id,
            "inputs": deepcopy(workflow.canonical_inputs),
        }

    def get_canonical_input_manifest(
        self, workflow_id: UUID
    ) -> CanonicalInputManifest:
        """Returns the validated, JSON-serializable recovery manifest."""
        snapshot = self.get_canonical_inputs(workflow_id)
        export_task_id = snapshot["export_task_id"]
        if export_task_id is None:
            raise ValueError(
                f"Workflow {workflow_id} has no canonical input snapshot"
            )
        return CanonicalInputManifest(
            workflow_id=workflow_id,
            export_task_id=export_task_id,
            inputs=tuple(snapshot["inputs"]),
        )

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def start_workflow(self, workflow_id: UUID):
        """
        Starts the workflow with the given UUID.

        Args:
            workflow_id (UUID): The UUID of the workflow to start.
        """
        logger.debug(f"[WFT] Starting workflow: workflow_id={workflow_id}")

        workflow: WorkflowRun = self.repository.get(workflow_id)
        workflow.start_workflow()
        self.save(workflow)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def complete_workflow(self, workflow_id: UUID):
        """
        Marks the workflow with the given UUID as completed.

        Args:
            workflow_id (UUID): The UUID of the workflow to complete.
        """
        logger.debug(f"[WFT] Completing workflow: workflow_id={workflow_id}")

        workflow: WorkflowRun = self.repository.get(workflow_id)
        workflow.complete_workflow()
        self.save(workflow)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def fail_workflow(self, workflow_id: UUID, error_message: str):
        """
        Marks the workflow with the given UUID as failed with an error message.

        Args:
            workflow_id (UUID): The UUID of the workflow to fail.
            error_message (str): The error message describing the failure.
        """
        logger.debug(f"[WFT] Failing workflow: workflow_id={workflow_id}, error_message={error_message}")

        workflow: WorkflowRun = self.repository.get(workflow_id)
        workflow.fail_workflow(error_message)
        self.save(workflow)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def start_task(self, task_id: UUID):
        """
        Starts the task with the given UUID.

        Args:
            task_id (UUID): The UUID of the task to start.
        """
        logger.debug(f"[WFT] Starting task: task_id={task_id}")

        task: Task = self.repository.get(task_id)
        task.start_task()
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def complete_task(self, task_id: UUID, message: str):
        """
        Marks the task with the given UUID as completed with a result message.

        Args:
            task_id (UUID): The UUID of the task to complete.
            message (str): The result message of the task.
        """
        logger.debug(f"[WFT] Completing task: task_id={task_id}, message={message}")

        task: Task = self.repository.get(task_id)
        task.complete_task(message)
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def fail_task(self, task_id: UUID, error_message: str):
        """
        Marks the task with the given UUID as failed with an error message.

        Args:
            task_id (UUID): The UUID of the task to fail.
            error_message (str): The error message describing the failure.
        """
        logger.debug(f"[WFT] Failing task: task_id={task_id}, error_message={error_message}")

        task: Task = self.repository.get(task_id)
        task.fail_task(error_message)
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def add_job_id(self, task_id, slurm_job_id):
        """
        Adds a Slurm job ID to the task with the given UUID.

        Args:
            task_id (UUID): The UUID of the task.
            slurm_job_id (str): The Slurm job ID to associate with the task.
        """
        logger.debug(f"[WFT] Adding job_id to task: task_id={task_id}, slurm_job_id={slurm_job_id}")

        task: Task = self.repository.get(task_id)
        task.add_job_id(slurm_job_id)
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def record_storage_provenance(self, task_id, target_key, evidence):
        """Persist observed storage provenance for an opaque result target."""
        target_key = str(target_key)
        task = self.repository.get(task_id)
        if task.storage_provenance.get(target_key) == evidence:
            return
        task.record_storage_provenance(target_key, deepcopy(evidence))
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def add_result(self, task_id, result):
        """
        Adds a result to the task with the given UUID.

        Args:
            task_id (UUID): The UUID of the task.
            result (Result): The Fabric result object to add to the task.
        """
        logger.debug(f"[WFT] Adding result to task: task_id={task_id}, result={result}")

        task: Task = self.repository.get(task_id)
        task.add_result(result)
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def update_task_status(self, task_id, status):
        """
        Updates the status of the task with the given UUID.

        Args:
            task_id (UUID): The UUID of the task.
            status (str): The new status of the task.
        """
        logger.debug(f"[WFT] Adding status to task: task_id={task_id}, status={status}")

        task: Task = self.repository.get(task_id)
        task.update_task_status(status)
        self.save(task)
        self._commit_view_updates()

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def update_task_progress(self, task_id, progress):
        """
        Updates the progress of the task with the given UUID.

        Args:
            task_id (UUID): The UUID of the task.
            progress (str): The updated progress of the task.
        """
        logger.debug(f"[WFT] Adding progress to task: task_id={task_id}, progress={progress}")

        task: Task = self.repository.get(task_id)
        task.update_task_progress(progress)
        self.save(task)
        self._commit_view_updates()

    def iter_workflow_tasks(self, workflow_id: UUID) -> Iterator[Task]:
        """
        Yields the tasks of a workflow, in the order they were added.

        Read errors are raised, not hidden: an unreadable history is not an
        empty one.

        Args:
            workflow_id (UUID): The UUID of the workflow.

        Yields:
            Task: One task aggregate at a time.
        """
        workflow: WorkflowRun = self.repository.get(workflow_id)
        for task_id in workflow.tasks:
            yield self.repository.get(task_id)

    def find_launcher_task(self, workflow_id: UUID) -> Optional[Task]:
        """
        Finds the launcher task that queued a workflow for a supervisor.

        Args:
            workflow_id (UUID): The UUID of the workflow.

        Returns:
            Task: The launcher task, or None when the workflow was not
                queued for a supervisor.

        Raises:
            Exception: When the workflow or one of its tasks cannot be read.
        """
        launcher = next((task for task
                         in self.iter_workflow_tasks(workflow_id)
                         if is_launcher_task(task)), None)
        logger.debug(f"[WFT] Launcher of workflow {workflow_id}: "
                     f"{launcher.id if launcher else None}")
        return launcher

    def claim_launcher_task(
            self, task_id: UUID, owner: str,
            lease_seconds: float = constants.LAUNCHER_CLAIM_LEASE_SECONDS
    ) -> bool:
        """
        Claims a launcher task for a supervisor, atomically.

        This is a compare-and-set on the task's event stream: the claim is
        appended as the next event of the task, and the event store accepts
        only one event per position. When two supervisors read the same task
        and both try to claim it, one of them loses and gets False.

        A claim is valid for ``lease_seconds``. The owner renews it by
        claiming again; a claim that was not renewed (for example because the
        supervisor crashed) can be taken over by any other owner. Renew well
        within the lease (the processor renews three times per lease). The
        lease compares the claim's timestamp with this process's clock, so
        supervisors must have clocks that agree to well within the lease; the
        event-store position, not the clock, is what keeps two claims apart.

        Args:
            task_id (UUID): The launcher task to claim.
            owner (str): Identity of the claiming supervisor.
            lease_seconds (float, optional): How long a claim stays valid.
                Defaults to constants.LAUNCHER_CLAIM_LEASE_SECONDS.

        Returns:
            bool: True when the caller now holds the claim.

        Raises:
            ValueError: If the task is not a launcher task.
            Exception: When the claim could not be committed for another
                reason than a lost race; it is rolled back, so the caller
                does not hold the claim.
        """
        task: Task = self.repository.get(task_id)
        if not is_launcher_task(task):
            raise ValueError(f"Task {task_id} is not a launcher task")
        now = datetime.now(timezone.utc)
        if task.is_claimed_by_other(owner, now, lease_seconds):
            logger.debug(f"[WFT] Launcher {task_id} is claimed by "
                         f"{task.claimed_by}, not claiming it for {owner}")
            return False
        task.claim_launcher(owner, now)
        try:
            self.save(task)
            self._commit_view_updates()
        except EventStoreConflict:
            self._discard_failed_transaction()
            logger.info(f"[WFT] Lost the claim on launcher {task_id} to "
                        f"another supervisor; {owner} does not run it")
            return False
        logger.debug(f"[WFT] {owner} claimed launcher {task_id}")
        return True

    def release_launcher_task(self, task_id: UUID, owner: str) -> bool:
        """
        Gives a claim up, so another supervisor can take the run over at once
        instead of after the lease has expired.

        Args:
            task_id (UUID): The launcher task.
            owner (str): Identity of the supervisor that holds the claim.

        Returns:
            bool: True when the claim was released; False when the owner did
                not hold it.

        Raises:
            Exception: When the release could not be committed for another
                reason than a concurrent change; it is rolled back, so the
                claim is still held.
        """
        task: Task = self.repository.get(task_id)
        if task.claimed_by != owner:
            logger.debug(f"[WFT] {owner} does not hold launcher {task_id} "
                         f"(held by {task.claimed_by}); nothing to release")
            return False
        task.release_launcher()
        try:
            self.save(task)
            self._commit_view_updates()
        except EventStoreConflict:
            self._discard_failed_transaction()
            logger.info(f"[WFT] Launcher {task_id} changed while {owner} "
                        f"released it; leaving the claim to its new owner")
            return False
        logger.debug(f"[WFT] {owner} released launcher {task_id}")
        return True

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def request_workflow_cancel(self, workflow_id: UUID, reason: str) -> None:
        """
        Records that a workflow must be cancelled. Whoever executes the
        workflow (the inline script or the detached supervisor) reads this
        and stops; asking again changes nothing.

        This is the internal mechanism, for example for a batched parent
        that passes its cancel on to its batches. It applies no permission
        rule and records no requester: a cancel that a user asks for goes
        through ``request_workflow_cancel_for_user``.

        Args:
            workflow_id (UUID): The workflow to cancel.
            reason (str): Why, for the record.
        """
        workflow: WorkflowRun = self.repository.get(workflow_id)
        if workflow.cancel_requested:
            logger.debug(f"[WFT] Cancel of workflow {workflow_id} was "
                         f"already requested")
            return
        logger.debug(f"[WFT] Requesting cancel of workflow {workflow_id}: "
                     f"{reason}")
        self._save_cancel_request(workflow, reason)

    @retry_on_database_conflict(max_retries=constants.DATABASE_CONFLICT_MAX_RETRIES)
    def request_workflow_cancel_for_user(self, workflow_id: UUID,
                                         requester_id: int,
                                         *, may_cancel_others: bool,
                                         reason: str) -> str:
        """
        Records a cancel request that a user asked for, if that user may
        cancel the workflow.

        The one checked entry point for every caller that acts for a user.
        The caller establishes who the requester is and whether they may
        cancel workflows of others; this method applies the rule
        (``WorkflowRun.may_be_cancelled_by``). The checks and the write run in
        the same retry, so when the workflow changes in between (it ends, or
        someone else cancels it), the retry reads it again and returns what
        is true at the write. Works on a tracker without views.

        Args:
            workflow_id (UUID): The workflow to cancel.
            requester_id (int): ID of the user who asks, from the same user
                IDs as the workflow's ``user``.
            may_cancel_others (bool): Whether the caller allows this requester
                to cancel workflows of other users. The caller decides who
                that is.
            reason (str): Why, recorded with the request; at most
                ``constants.CANCEL_REASON_MAX_LENGTH`` characters.

        Returns:
            str: One of ``constants.cancel_outcome``: ``REQUESTED`` when the
                request was recorded now; otherwise nothing was recorded:
                ``NOT_FOUND`` (no such workflow), ``NOT_ALLOWED`` (not its
                user and not allowed to cancel for others; said before
                anything about the workflow's state), ``FINISHED`` or ``ALREADY_REQUESTED``.

        Raises:
            ValueError: If the reason is longer than
                ``constants.CANCEL_REASON_MAX_LENGTH``.
        """
        if len(reason) > constants.CANCEL_REASON_MAX_LENGTH:
            raise ValueError(
                f"The cancel reason has {len(reason)} characters; at most "
                f"{constants.CANCEL_REASON_MAX_LENGTH} are allowed")
        workflow = self._find_workflow(workflow_id)
        refusal = self._refuse_cancel_for_user(
            workflow_id, workflow, requester_id, may_cancel_others)
        if refusal is not None:
            return refusal
        self._save_cancel_request(workflow, reason, requester_id)
        relation = ("owner" if workflow.user == requester_id
                    else f"for user {workflow.user}")
        logger.info(f"[WFT] User {requester_id} ({relation}) requested "
                    f"cancel of "
                    f"workflow {workflow_id}: {reason}")
        return constants.cancel_outcome.REQUESTED

    def _find_workflow(self, workflow_id: UUID) -> Optional[WorkflowRun]:
        """
        Reads a workflow, if there is one with this ID.

        Args:
            workflow_id (UUID): The workflow to read.

        Returns:
            Optional[WorkflowRun]: The workflow; None when no aggregate has
                this ID or it is not a workflow (for example a task).
        """
        try:
            aggregate = self.repository.get(workflow_id)
        except AggregateNotFoundError:
            return None
        if not isinstance(aggregate, WorkflowRun):
            return None
        return aggregate

    @staticmethod
    def _refuse_cancel_for_user(workflow_id: UUID,
                                workflow: Optional[WorkflowRun],
                                requester_id: int,
                                may_cancel_others: bool) -> Optional[str]:
        """
        Decides whether a user's cancel request records nothing, and logs it.

        The permission check comes before the workflow's state, so a user who
        may not cancel learns nothing about someone else's workflow.

        Args:
            workflow_id (UUID): The workflow to cancel.
            workflow (Optional[WorkflowRun]): That workflow; None if not found.
            requester_id (int): ID of the user who asks.
            may_cancel_others (bool): Whether the caller allows this requester
                to cancel workflows of other users.

        Returns:
            Optional[str]: The ``constants.cancel_outcome`` that records
                nothing, or None when the request must be recorded.
        """
        outcomes = constants.cancel_outcome
        if workflow is None:
            logger.info(f"[WFT] User {requester_id} asked to cancel workflow "
                        f"{workflow_id}, which does not exist")
            return outcomes.NOT_FOUND
        if not workflow.may_be_cancelled_by(
                requester_id, may_cancel_others=may_cancel_others):
            logger.info(f"[WFT] User {requester_id} may not cancel workflow "
                        f"{workflow_id} of user {workflow.user}: not its "
                        f"owner and not allowed to cancel for others")
            return outcomes.NOT_ALLOWED
        if workflow.finished:
            logger.info(f"[WFT] Workflow {workflow_id} already finished; not "
                        f"recording the cancel of user {requester_id}")
            return outcomes.FINISHED
        if workflow.cancel_requested:
            logger.info(f"[WFT] Cancel of workflow {workflow_id} was already "
                        f"requested; not recording the one of user "
                        f"{requester_id}")
            return outcomes.ALREADY_REQUESTED
        return None

    def _save_cancel_request(self, workflow: WorkflowRun, reason: str,
                             requester_id: Optional[int] = None) -> None:
        """
        Records the cancel request on the workflow and stores it.

        Args:
            workflow (WorkflowRun): The workflow, as just read.
            reason (str): Why, for the record.
            requester_id (Optional[int]): ID of the user who asked; None for
                an internal request.
        """
        workflow.request_cancel(reason, requester_id)
        self.save(workflow)
        self._commit_view_updates()

    @retry_on_database_conflict(
        max_retries=constants.DATABASE_READ_MAX_RETRIES)
    def is_workflow_cancel_requested(self, workflow_id: UUID) -> bool:
        """
        Whether a cancel was requested for the workflow.

        Args:
            workflow_id (UUID): The workflow to check.

        Returns:
            bool: True once request_workflow_cancel() was called for it.
        """
        workflow: WorkflowRun = self.repository.get(workflow_id)
        return workflow.cancel_requested

    @retry_on_database_conflict(
        max_retries=constants.DATABASE_READ_MAX_RETRIES)
    def is_workflow_finished(self, workflow_id: UUID) -> bool:
        """
        Whether the workflow already completed or failed.

        Args:
            workflow_id (UUID): The workflow to check.

        Returns:
            bool: True once the workflow reached a final state.
        """
        workflow: WorkflowRun = self.repository.get(workflow_id)
        return workflow.finished

    @retry_on_database_conflict(
        max_retries=constants.DATABASE_READ_MAX_RETRIES)
    def raise_if_cancel_requested(self, workflow_id: UUID) -> None:
        """
        Stops the caller when a cancel was requested for the workflow. Call it
        between the steps of a workflow run.

        Args:
            workflow_id (UUID): The workflow that is being run.

        Raises:
            WorkflowCancelled: When request_workflow_cancel() was called.
        """
        workflow: WorkflowRun = self.repository.get(workflow_id)
        if workflow.cancel_requested:
            raise WorkflowCancelled(
                f"Workflow {workflow_id} was cancelled: "
                f"{workflow.cancel_reason}")

    @staticmethod
    def _discard_failed_transaction() -> None:
        """Roll back after a rejected write, when there is a session."""
        try:
            EngineManager.rollback()
        except AttributeError:
            logger.debug("[WFT] No database session to roll back")

    def commit_open_transaction(self) -> None:
        """
        Commits what was saved on a datastore that leaves the transaction to
        its caller (the scoped-session store); other stores commit on save.

        Use this after ``save()`` for aggregates that are not written through
        one of the tracker's own methods.
        """
        scoped_session = getattr(
            getattr(self.factory, "datastore", None), "scoped_session", None)
        if scoped_session is not None:
            scoped_session.commit()

    def release_database_connections(self) -> None:
        """
        Gives this tracker's database connections back, for a thread that is
        done with its own tracker.
        """
        datastore = getattr(self.factory, "datastore", None)
        if getattr(datastore, "scoped_session", None) is not None:
            datastore.scoped_session.remove()
        elif getattr(datastore, "engine", None) is not None:
            datastore.engine.dispose()
