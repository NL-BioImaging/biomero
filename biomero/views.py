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
from typing import Any, Callable, Dict, Iterable, Optional, Tuple
from uuid import UUID

from eventsourcing.application import AggregateNotFoundError
from eventsourcing.persistence import PersistenceError, Tracking
from eventsourcing.persistence import IntegrityError as EventSourcingIntegrityError
from eventsourcing.application import ProcessingEvent
from eventsourcing.system import ProcessApplication
from eventsourcing.dispatch import singledispatchmethod
import logging
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.sql import func
from biomero.eventsourcing import (
    WorkflowRun, Task, WorkflowTracker, is_launcher_task)
from biomero.database import (
    EngineManager, JobView, TaskExecution, JobProgressView,
    WorkflowProgressView, is_retryable_conflict, retry_on_database_conflict)
from biomero.constants import (
    CONVERSION_SCRIPT,
    CONVERT_TASK_PREFIX,
    DATABASE_CONFLICT_MAX_RETRIES,
    IMAGE_EXPORT_SCRIPT,
    IMAGE_IMPORT_SCRIPT,
    IMPORT_RESULTS_SCRIPT,
    INFRASTRUCTURE_TASK_PREFIXES,
    LEGACY_CLAIMED_STATUS,
    launcher_params,
    PROGRESS_CONVERTING,
    PROGRESS_DONE,
    PROGRESS_POSTPROCESSING,
    PROGRESS_RETRIEVING,
    PROGRESS_RUNNING,
    PROGRESS_STARTED,
    PROGRESS_TRANSFERRING,
    REMOTE_SHALLOWER_TASK_NAME,
    RUN_WF_BATCHED_SCRIPT,
    RUN_WF_SCRIPT,
    TASK_STATUS_CREATED,
    TASK_STATUS_UNKNOWN,
    workflow_status as wfs,
)

logger = logging.getLogger(__name__)

# What `import biomero` exposes from this module.
__all__ = ["JobAccounting", "JobProgress", "WorkflowProgress",
           "WorkflowAnalytics"]

# A view application only has its own event store, so an aggregate the tracker
# created is not in it. Since a workflow may now be run by a process that did
# not create it (a detached supervisor claims launchers, see
# WorkflowTracker.claim_launcher_task), the views have to be able to look those
# aggregates up rather than relying on what they saw go past in memory.
_tracker = None

# What a lookup in the tracker or a view table can raise on a database problem:
# the tracker's repository wraps database errors in eventsourcing's
# PersistenceError subclasses, the view tables raise SQLAlchemy's.
LOOKUP_ERRORS = (SQLAlchemyError, PersistenceError)


def tracker_repository():
    """Read-only access to the workflow tracker's aggregates."""
    global _tracker
    if _tracker is None:
        _tracker = WorkflowTracker()
    return _tracker.repository


def rollback_view_session(description: str) -> None:
    """Roll the shared session back after a failed view operation.

    Without it the next use of the scoped session raises
    ``PendingRollbackError``. A rollback that fails too (the connection is
    gone) is logged, not raised: view handlers run inside the producer's
    ``save()``, which must not raise after its event is stored.

    Args:
        description (str): What failed, for the log message.
    """
    try:
        EngineManager.rollback()
        logger.debug(f"Rolled back the view session after {description}")
    except Exception:
        logger.warning(f"Rollback of the view session after {description} "
                       f"failed; the session was removed", exc_info=True)


def get_tracker_aggregate(aggregate_id: UUID, kind: str) -> Optional[Any]:
    """Look an aggregate up in the workflow tracker.

    A missing aggregate and a database error are logged as a WARNING (with the
    traceback for the latter) and reported as None: projections run inside the
    producer's ``save()``, which would otherwise raise after its event is
    already stored (and a retry could then duplicate the work). Programming
    errors still propagate. The tracker reads through its own connection, so
    the shared session (which holds the producer's pending event) is left
    alone: rolling it back here would discard that event.

    Args:
        aggregate_id (UUID): ID of the workflow or task.
        kind (str): What the aggregate is, for the log message.

    Returns:
        The aggregate, or None if it could not be read.
    """
    try:
        return tracker_repository().get(aggregate_id)
    except AggregateNotFoundError:
        logger.warning(f"{kind} {aggregate_id} not found in the workflow "
                       f"tracker")
    except LOOKUP_ERRORS:
        logger.warning(f"{kind} {aggregate_id} could not be read from the "
                       f"workflow tracker", exc_info=True)
    return None


def first_view_row(query: Callable, description: str) -> Optional[Any]:
    """Look a row up in a view table through the producer's shared session.

    Like ``get_tracker_aggregate``, a database error is a WARNING with the
    traceback, the session is rolled back and the lookup reports None.

    Args:
        query (Callable): Function that takes the session and returns the row.
        description (str): What is looked up, for the log message.

    Returns:
        The row, or None if there is none or it could not be read.
    """
    try:
        return query(EngineManager.get_session())
    except LOOKUP_ERRORS:
        logger.warning(f"{description} could not be read from its view "
                       f"table", exc_info=True)
        rollback_view_session(f"reading {description}")
        return None


def write_view_row(description: str, write: Callable, commit: bool = True) -> None:
    """Write to a view table and commit, or leave the commit to the caller.

    A conflicting write (an ``IntegrityError``, or a database error that
    ``is_retryable_conflict``) is rolled back and re-raised, so that the
    caller's ``retry_on_database_conflict`` can retry it. Any other database
    error (a missing table, a lost connection) is a WARNING with the
    traceback and is not raised: view writes run inside the producer's
    ``save()``, which must not raise after its event is stored. The view then
    misses this write until it is rebuilt.

    Args:
        description (str): What is written, for the log.
        write (Callable): Function that changes the view through the given session.
        commit (bool): False while a ``ViewProjection`` projects an event:
            the write is only flushed, then committed with the position.
    """
    session = EngineManager.get_session()
    try:
        write(session)
        if commit:
            session.commit()
        else:
            session.flush()
    except LOOKUP_ERRORS as error:
        rollback_view_session(f"writing {description}")
        if isinstance(error, IntegrityError) or is_retryable_conflict(error):
            # retry_on_database_conflict logs the conflict.
            raise
        logger.warning(f"Could not write {description} to its view "
                       f"table; the view misses this write until it is "
                       f"rebuilt", exc_info=True)


def resolve_workflow_owner(workflows: Dict[UUID, dict],
                           wf_id: UUID) -> Optional[dict]:
    """Return a workflow's user and group, looked up in the tracker if unseen.

    The tracker is the source for every projection, so the result does not
    depend on whether another projection has processed the workflow yet.

    Args:
        workflows (Dict[UUID, dict]): The projection's cache of ``{"user": ..., "group": ...}``
            per workflow ID; filled in when the workflow is looked up.
        wf_id (UUID): ID of the workflow.

    Returns:
        The cached owner, or None if the workflow is unknown to the tracker.
    """
    if wf_id not in workflows:
        workflow = get_tracker_aggregate(wf_id, "Workflow")
        if workflow is not None:
            workflows[wf_id] = {"user": workflow.user,
                                "group": workflow.group}
    return workflows.get(wf_id)


# Statuses of the result import that are phases of a running workflow.
IMPORT_PHASES = (wfs.IMPORTING, wfs.IMPORTED, wfs.POSTPROCESSING)


def workflow_phase_for(task_name: str, status: Optional[str] = None,
                       task_progress: Optional[str] = None) -> Tuple[str, str]:
    """Return the workflow status and progress that a running task implies.

    One table for both TaskStarted (no task status yet) and StatusUpdated, so
    the two cannot disagree about a phase.

    Args:
        task_name (str): Name of the task.
        status (Optional[str]): The task's reported status; None when the task just started.
        task_progress (Optional[str]): The workflow task's own progress (e.g. ``"43%"``), if
            reported; it moves the progress within the running phase.

    Returns:
        Tuple of the workflow status and the progress string.
    """
    name = task_name.lower()
    if name == IMAGE_EXPORT_SCRIPT.lower():
        return wfs.TRANSFERRING, PROGRESS_TRANSFERRING
    if name.startswith(CONVERT_TASK_PREFIX) or name == CONVERSION_SCRIPT.lower():
        return wfs.CONVERTING, PROGRESS_CONVERTING
    if name == IMAGE_IMPORT_SCRIPT.lower():
        if status == wfs.POSTPROCESSING:
            return wfs.POSTPROCESSING, PROGRESS_POSTPROCESSING
        return wfs.RETRIEVING, PROGRESS_RETRIEVING
    if name == IMPORT_RESULTS_SCRIPT.lower():
        progress = (PROGRESS_POSTPROCESSING if status == wfs.POSTPROCESSING
                    else PROGRESS_RETRIEVING)
        # Only an import phase moves the run; the task's own outcome (FAILED,
        # CANCELLED) must not end it before the workflow events do.
        return (status if status in IMPORT_PHASES else wfs.IMPORTING), progress
    if name in (RUN_WF_SCRIPT.lower(), RUN_WF_BATCHED_SCRIPT.lower()):
        return wfs.RUNNING, PROGRESS_RUNNING
    # Unknown task types (the user's workflow): JOB_ prefix on the status.
    progress = (interpolate_task_progress(task_progress) if task_progress
                else PROGRESS_RUNNING)
    return wfs.JOB_STATUS + (status or wfs.RUNNING), progress


def interpolate_task_progress(task_progress: str) -> str:
    """Map a workflow task's own progress onto the running-to-retrieving span.

    Args:
        task_progress (str): The task's progress, e.g. ``"43%"``.

    Returns:
        The progress of the whole workflow, e.g. ``"71.2%"`` for 43%.
    """
    baseline = int(PROGRESS_RUNNING.strip("%"))
    upper_limit = int(PROGRESS_RETRIEVING.strip("%"))
    task_value = int(task_progress.strip("%"))
    return f"{baseline + (task_value / 100) * (upper_limit - baseline)}%"


def is_infrastructure_task(task_name: str) -> bool:
    """Whether a task name belongs to BIOMERO infrastructure, not the user."""
    return task_name.lower().startswith(INFRASTRUCTURE_TASK_PREFIXES)


def first_user_task_name(task_infos: Iterable[dict]) -> Optional[str]:
    """Return the first task that is not BIOMERO infrastructure, in order."""
    for task_info in task_infos:
        task_name = task_info.get("task_name", "")
        if not is_infrastructure_task(task_name):
            return task_name
    return None


def first_chosen_workflow(task_infos: Iterable[dict]) -> Optional[str]:
    """Return the first workflow a launcher task was queued for, in order."""
    for task_info in task_infos:
        chosen_workflows = task_info.get("chosen_workflows")
        if chosen_workflows:
            return chosen_workflows[0]
    return None


def chosen_workflows_of(task) -> list:
    """Return the workflows a launcher task was queued for (else none).

    Args:
        task: A Task aggregate or Task.TaskCreated event.
    """
    if not is_launcher_task(task):
        return []
    return list(task.params.get(launcher_params.WORKFLOWS) or [])


# ------------------- View Listener Applications ------------------ #


class ViewProjection(ProcessApplication):
    """Base of the view projections: one process projects an event, once.

    Every process with a ``SlurmClient`` runs its own copy of each projection
    inside the producer's ``save()``, and all copies share one tracking
    position per projection in the database. An event is projected in one
    transaction with its position, on top of the stored state:

    - The position is locked first (``lock_position``), so a second copy waits
      for the first, then finds the event projected and skips it. Where the
      database cannot lock (SQLite, for tests), the copy that records its
      position last loses and rolls its view write back before it skips. A
      conflict that the database reported (it has a cause) is raised, for
      ``retry_on_database_conflict``.
    - The view writes of the event are only flushed (``projecting_event``) and
      committed once, with the position.
    - A copy writes whole rows from what it caches, so its caches are only
      valid while it projected the previous event itself. Otherwise the caches
      named in ``cache_names`` are dropped and looked up again, in the tracker
      or the view's table.
    """

    # Attributes holding a projection's cached state, dropped when invalid.
    cache_names: Tuple[str, ...] = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cached_position: Optional[int] = None  # what the caches are valid for
        self.projecting_event = False  # its view writes are committed with it

    def process_event(self, domain_event: Any, tracking: Tracking) -> None:
        """Project an event unless another process already projected it.

        Args:
            domain_event (Any): The event to project.
            tracking (Tracking): Position of the event in the leader's log.

        Raises:
            EventSourcingIntegrityError: If recording the position conflicts
                in the database, or although no process has recorded it.
        """
        recorded_position = self.lock_position(tracking.application_name)
        if (recorded_position is not None
                and recorded_position >= tracking.notification_id):
            rollback_view_session("an event that another process projected")
            self.skip_already_projected(domain_event, tracking)
            return
        if recorded_position != self.cached_position:
            logger.debug(f"[{self.name}] Another process projected since "
                         f"position {self.cached_position}: dropping cached state")
            self.drop_cached_state()
        self.cached_position = None  # valid again once this event is committed
        self.projecting_event = True
        try:
            super().process_event(domain_event, tracking)
            self.commit_event(domain_event, tracking)
        except EventSourcingIntegrityError as conflict:
            # Without a cause, event sourcing found the position recorded;
            # with one, the database refused the write.
            rollback_view_session("a conflicting position")
            if (conflict.__cause__ is not None
                    or not self.is_already_projected(tracking)):
                raise
            self.skip_already_projected(domain_event, tracking)
        except Exception:
            # Do not leave the view write and the position lock pending in
            # the shared session.
            rollback_view_session(f"a failed {type(domain_event).__name__}")
            raise
        finally:
            self.projecting_event = False

    def _record(self, processing_event: ProcessingEvent) -> list:
        """Record the position, locked again: a rollback in a handler (a retried
        conflict) released the lock taken by ``process_event``."""
        self.lock_position(processing_event.tracking.application_name)
        return super()._record(processing_event)

    def lock_position(self, leader_name: str) -> Optional[int]:
        """Return this projection's recorded position, locking its tracking row.

        The row stays locked (where the database supports it) until the
        session ends its transaction. A recorder with an engine of its own
        does not share the views' session and locks nothing (test fixtures only).

        Args:
            leader_name (str): Name of the application whose events are followed.

        Returns:
            The position of the last event projected by any process, or None
            if there is none yet (and so no row to lock).
        """
        datastore = getattr(self.recorder, "datastore", None)
        if getattr(datastore, "scoped_session", None) is None:
            return self.recorder.max_tracking_id(leader_name)
        tracking_record = self.recorder.tracking_record_cls
        position_row = EngineManager.get_session().query(
            tracking_record.notification_id).filter_by(
            application_name=leader_name).with_for_update().first()
        return position_row.notification_id if position_row else None

    def commit_event(self, domain_event: Any, tracking: Tracking) -> None:
        """Commit the event's view writes with its position.

        A failed commit is a WARNING, not raised: ``save()`` must not fail
        after the producer's event is stored. The view misses the event until
        it is rebuilt.
        """
        try:
            EngineManager.commit()
        except LOOKUP_ERRORS:
            logger.warning(f"[{self.name}] Could not commit the view update "
                           f"for {type(domain_event).__name__}; the view "
                           f"misses this event until it is rebuilt",
                           exc_info=True)
            return
        self.cached_position = tracking.notification_id

    def is_already_projected(self, tracking: Tracking) -> bool:
        """Whether this projection's tracking position includes the event."""
        return self.recorder.has_tracking_id(
            tracking.application_name, tracking.notification_id)

    def skip_already_projected(self, domain_event: Any,
                               tracking: Tracking) -> None:
        """Skip an event that another process projected; drop the caches."""
        logger.debug(f"[{self.name}] Skipping {type(domain_event).__name__} "
                     f"(notification {tracking.notification_id}): already "
                     f"projected by another process; dropping cached state")
        self.drop_cached_state()

    def drop_cached_state(self) -> None:
        """Forget what this projection cached; it looks up what it misses."""
        for cache_name in self.cache_names:
            getattr(self, cache_name).clear()


class JobAccounting(ViewProjection):
    cache_names = ("workflows", "tasks", "jobs")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # State tracking
        self.workflows = {}  # {wf_id: {"user": user, "group": group}}
        self.tasks = {}      # {task_id: wf_id}
        self.jobs = {}       # {job_id: (task_id, user, group)}

    def resolve_workflow(self, wf_id):
        """Look a workflow up when we did not see it started ourselves."""
        return resolve_workflow_owner(self.workflows, wf_id)

    def resolve_task(self, task_id):
        """Look a task up when we did not see it created ourselves."""
        if task_id not in self.tasks:
            task_agg = get_tracker_aggregate(task_id, "Task")
            if task_agg is not None:
                self.tasks[task_id] = task_agg.workflow_id
                self.resolve_workflow(task_agg.workflow_id)
        return self.tasks.get(task_id)

    @singledispatchmethod
    def policy(self, domain_event: Any, process_event: ProcessingEvent) -> None:
        """Default policy"""

    @policy.register(WorkflowRun.WorkflowInitiated)
    def _(self, domain_event: WorkflowRun.WorkflowInitiated,
          process_event: ProcessingEvent) -> None:
        """Handle WorkflowInitiated event"""
        user = domain_event.user
        group = domain_event.group
        wf_id = domain_event.originator_id

        # Track workflow
        self.workflows[wf_id] = {"user": user, "group": group}
        logger.debug(f"Workflow initiated: wf_id={wf_id}, user={user}, group={group}")

        # Optionally, persist this state if needed
        # Optionally, add an event to do that, then save via collect
        # process_event.collect_events(jobaccount, wfView)

    @policy.register(WorkflowRun.TaskAdded)
    def _(self, domain_event: WorkflowRun.TaskAdded,
          process_event: ProcessingEvent) -> None:
        """Handle TaskAdded event"""
        task_id = domain_event.task_id
        wf_id = domain_event.originator_id

        # Track task
        self.tasks[task_id] = wf_id
        logger.debug(f"Task added: task_id={task_id}, wf_id={wf_id}")

        # Optionally, persist this state if needed
        # use .collect_events(agg) instead of .save(agg)
        # process_event.collect_events(taskView)

    @policy.register(Task.JobIdAdded)
    def _(self, domain_event: Task.JobIdAdded,
          process_event: ProcessingEvent) -> None:
        """Handle JobIdAdded event"""
        # Grab event payload
        job_id = domain_event.job_id
        task_id = domain_event.originator_id

        # Find workflow and user/group for the task
        wf_id = self.resolve_task(task_id)
        if wf_id:
            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                user = workflow_info["user"]
                group = workflow_info["group"]

                # Track job
                self.jobs[job_id] = (task_id, user, group)
                logger.debug(f"Job added: job_id={job_id}, task_id={task_id}, user={user}, group={group}")

                # Update view table
                self.update_view_table(job_id, user, group, task_id)
        else:
            logger.debug(f"JobIdAdded event ignored: task_id={task_id} not found in tasks")

        # use .collect_events(agg) instead of .save(agg)
        # process_event.collect_events(jobaccount)

    @retry_on_database_conflict(max_retries=DATABASE_CONFLICT_MAX_RETRIES)
    def update_view_table(self, job_id: int, user: int, group: int,
                          task_id: UUID) -> None:
        """Update the view table with new job information.

        Uses merge (upsert) so that if SLURM recycles a job ID the new
        task_id/user/group overwrites the stale row instead of silently
        failing and leaving the old mapping in place.

        Args:
            job_id (int): The Slurm job ID.
            user (int): The ID of the user who owns the workflow.
            group (int): The group ID of the workflow.
            task_id (UUID): The task the job belongs to.
        """
        write_view_row(
            f"job {job_id}",
            lambda session: session.merge(JobView(
                slurm_job_id=job_id, user=user, group=group,
                task_id=task_id)),
            commit=not self.projecting_event)
        logger.debug(f"Upserted job into view table: job_id={job_id}, user={user}, group={group}, task_id={task_id}")

    def get_jobs(self, user=None, group=None):
        """Retrieve jobs for a specific user and/or group.

        Args:
            user (int, optional): The user ID to filter by.
            group (int, optional): The group ID to filter by.

        Returns:
            Dictionary of user IDs to lists of job IDs if no user is specified.
            Dictionary with a single user ID key and a list of job IDs if user is specified.

        Raises:
            ValueError: If neither user nor group is provided.
        """
        if user is None and group is None:
            # Retrieve all jobs grouped by user
            with EngineManager.get_session() as session:
                jobs = session.query(JobView.user, JobView.slurm_job_id).all()
                user_jobs = {}
                for user_id, job_id in jobs:
                    if user_id not in user_jobs:
                        user_jobs[user_id] = []
                    user_jobs[user_id].append(job_id)
                return user_jobs
        else:
            with EngineManager.get_session() as session:
                query = session.query(JobView.slurm_job_id)

                if user is not None:
                    query = query.filter_by(user=user)

                if group is not None:
                    query = query.filter_by(group=group)

                jobs = query.all()
                result = {user: [job.slurm_job_id for job in jobs]}
                logger.debug(f"Retrieved jobs for user={user} and group={group}: {result}")
                return result

    def get_task_id(self, job_id):
        """
        Retrieve the task ID associated with a given job ID.

        Args:
            job_id (int): The job ID (slurm_job_id) to look up.

        Returns:
            UUID: The task ID associated with the job ID, or None if not found.
        """
        with EngineManager.get_session() as session:
            try:
                task_id = session.query(JobView.task_id).filter(JobView.slurm_job_id == job_id).one_or_none()
                logger.debug(f"Retrieved task_id={task_id[0] if task_id else None} for job_id={job_id}")
                return task_id[0] if task_id else None
            except SQLAlchemyError:
                logger.error(f"Failed to retrieve task_id for job_id={job_id}", exc_info=True)
                return None


class WorkflowProgress(ViewProjection):
    cache_names = ("workflows", "tasks")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # State tracking: {workflow_id: {"status": status, "progress": progress, "user": user, "group": group}}
        self.workflows = {}
        self.tasks = {}  # {task_id: {"workflow_id": wf_id, "task_name": task_name}}

    def resolve_workflow(self, wf_id):
        """Reload a workflow from this projection's own table after a restart."""
        if wf_id not in self.workflows:
            # Borrow the producer's scoped session. Closing it here would
            # roll back the event currently notifying this cold listener.
            row = first_view_row(
                lambda session: session.query(WorkflowProgressView).filter_by(
                    workflow_id=wf_id).first(),
                f"[WFP] Workflow {wf_id}")
            if row:
                self.workflows[wf_id] = {
                    "status": row.status,
                    "progress": row.progress,
                    "user": row.user,
                    "group": row.group,
                    "name": row.name,
                    "task": row.task,
                    "start_time": row.start_time
                }
        return self.workflows.get(wf_id)

    def resolve_task(self, task_id):
        """Look a task up when we did not see it added to its workflow.

        A task seen created but not added (another process projected its
        TaskAdded) has no workflow yet, so it is looked up too.
        """
        if self.tasks.get(task_id, {}).get("workflow_id") is None:
            task_agg = get_tracker_aggregate(task_id, "Task")
            if task_agg is not None:
                self.tasks[task_id] = {
                    "task_name": task_agg.task_name,
                    "workflow_id": task_agg.workflow_id,
                    "is_launcher": is_launcher_task(task_agg),
                    "chosen_workflows": chosen_workflows_of(task_agg),
                    # The task's latest reported progress, which a cached
                    # workflow row does not hold (a task without progress
                    # events has no such attribute).
                    "progress": getattr(task_agg, "progress", None)
                }
                self.resolve_workflow(task_agg.workflow_id)
        return self.tasks.get(task_id)

    def skip_remote_shallower(self, task_id, task_info, event_name):
        """Leave the analysis progress alone for a remote shallower helper task.

        Args:
            task_id: ID of the task the event belongs to.
            task_info: The projection's info for that task, or None.
            event_name: Name of the event, for the log.

        Returns:
            True if the event was for a helper task and has been handled.
        """
        if not task_info or task_info["task_name"] != REMOTE_SHALLOWER_TASK_NAME:
            return False
        logger.debug(f"[WFP] Ignoring {event_name} of remote shallower task "
                     f"{task_id}: it does not change the analysis progress")
        return True

    @singledispatchmethod
    def policy(self, domain_event: Any, process_event: ProcessingEvent) -> None:
        """Default policy"""
        pass

    @policy.register(WorkflowRun.WorkflowInitiated)
    def _(self, domain_event: WorkflowRun.WorkflowInitiated,
          process_event: ProcessingEvent) -> None:
        """Handle WorkflowInitiated event"""
        user = domain_event.user
        group = domain_event.group
        wf_id = domain_event.originator_id
        name = domain_event.name
        start_time = domain_event.timestamp

        # Track workflow with user, group, and INITIATED status
        self.workflows[wf_id] = {"status": wfs.INITIALIZING,
                                 "progress": PROGRESS_STARTED,
                                 "user": user,
                                 "group": group,
                                 "name": name,
                                 "task": None,
                                 "start_time": start_time}
        logger.debug(f"[WFP] Workflow initiated: wf_id={wf_id}, name={name}, user={user}, group={group}, "
                     f"status={wfs.INITIALIZING} -- {domain_event.__dict__}")
        self.update_view_table(wf_id)

    @policy.register(WorkflowRun.WorkflowCompleted)
    def _(self, domain_event: WorkflowRun.WorkflowCompleted,
          process_event: ProcessingEvent) -> None:
        wf_id = domain_event.originator_id
        # Defensive check: ensure workflow exists in our dictionary
        if not self.resolve_workflow(wf_id):
            logger.warning(f"[WFP] WorkflowCompleted event for unknown workflow: wf_id={wf_id}. Skipping status update.")
            return

        self.workflows[wf_id]["status"] = wfs.DONE
        self.workflows[wf_id]["progress"] = PROGRESS_DONE
        logger.debug(f"[WFP] Status updated: wf_id={wf_id}, status={wfs.DONE} -- {domain_event.__dict__}")
        self.update_view_table(wf_id)

    @policy.register(WorkflowRun.WorkflowFailed)
    def _(self, domain_event: WorkflowRun.WorkflowFailed,
          process_event: ProcessingEvent) -> None:
        wf_id = domain_event.originator_id
        # Defensive check: ensure workflow exists in our dictionary
        if not self.resolve_workflow(wf_id):
            logger.warning(f"[WFP] WorkflowFailed event for unknown workflow: wf_id={wf_id}. Skipping status update.")
            return

        self.workflows[wf_id]["status"] = wfs.FAILED
        logger.debug(f"[WFP] Status updated: wf_id={wf_id}, status={wfs.FAILED} -- {domain_event.__dict__}")
        self.update_view_table(wf_id)

    @policy.register(WorkflowRun.CancelRequested)
    def _(self, domain_event: WorkflowRun.CancelRequested,
          process_event: ProcessingEvent) -> None:
        """Show the workflow as cancelling until its run stops.

        ``reconcile_with_stored_row`` keeps a workflow that already ended as it is.
        """
        wf_id = domain_event.originator_id
        if not self.resolve_workflow(wf_id):
            logger.warning(f"[WFP] CancelRequested event for unknown workflow: wf_id={wf_id}. Skipping status update.")
            return

        self.workflows[wf_id]["status"] = wfs.CANCELLING
        logger.debug(f"[WFP] Status updated: wf_id={wf_id}, status={wfs.CANCELLING} -- {domain_event.__dict__}")
        self.update_view_table(wf_id)

    @policy.register(WorkflowRun.TaskAdded)
    def _(self, domain_event: WorkflowRun.TaskAdded,
          process_event: ProcessingEvent) -> None:
        """Handle TaskAdded event"""
        task_id = domain_event.task_id
        wf_id = domain_event.originator_id

        # Track task to workflow mapping
        task_info = self.resolve_task(task_id)
        if self.skip_remote_shallower(task_id, task_info, "TaskAdded"):
            return
        if task_info:
            task_info["workflow_id"] = wf_id
            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                workflow_info["task"] = task_info["task_name"]
        logger.debug(f"[WFP] Task added: task_id={task_id}, wf_id={wf_id} -- {domain_event.__dict__}")
        if self.resolve_workflow(wf_id):
            self.update_view_table(wf_id)

    @policy.register(Task.TaskCreated)
    def _(self, domain_event: Task.TaskCreated,
          process_event: ProcessingEvent) -> None:
        task_id = domain_event.originator_id
        task_name = domain_event.task_name

        # Store the task name and its workflow: another process may project
        # the TaskAdded event.
        self.tasks[task_id] = {
            "task_name": task_name,
            "workflow_id": domain_event.workflow_id,
            "is_launcher": is_launcher_task(domain_event),
            "chosen_workflows": chosen_workflows_of(domain_event),
            "progress": None
            }
        logger.debug(f"[WFP] Task created: task_id={task_id}, task_name={task_name} -- {domain_event.__dict__}")

    @policy.register(Task.TaskStarted)
    def _(self, domain_event: Task.TaskStarted,
          process_event: ProcessingEvent) -> None:
        """Persist the current task and its initial workflow phase."""
        task_id = domain_event.originator_id
        task_info = self.resolve_task(task_id)
        if self.skip_remote_shallower(task_id, task_info, "TaskStarted"):
            return
        if task_info:
            wf_id = task_info["workflow_id"]
            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                task_name = task_info["task_name"]
                workflow_info["task"] = task_name
                workflow_info["status"], workflow_info["progress"] = (
                    workflow_phase_for(task_name))

                logger.debug(
                             f"[WFP] Task started: wf_id={wf_id}, task_id={task_id}, "
                             f"task_name={task_name} -- {domain_event.__dict__}"
                )
                self.update_view_table(wf_id)

    @policy.register(Task.StatusUpdated)
    def _(self, domain_event: Task.StatusUpdated,
          process_event: ProcessingEvent) -> None:
        """Handle Task StatusUpdated event"""
        task_id = domain_event.originator_id
        status = domain_event.status

        # Get the workflow ID and task name associated with this task
        task_info = self.resolve_task(task_id)
        if self.skip_remote_shallower(task_id, task_info, "StatusUpdated"):
            return
        if task_info:
            wf_id = task_info["workflow_id"]
            task_name = task_info["task_name"]

            # A claim is its own event now, but 2.9 betas stored it as the
            # status CLAIMED. That is supervisor bookkeeping, not workflow
            # execution, and must stay out of the view. The
            # first real task's TaskStarted event will set the visible phase.
            if task_info.get("is_launcher") and status == LEGACY_CLAIMED_STATUS:
                logger.debug(
                             f"[WFP] Ignoring detached launcher claim: "
                             f"task_id={task_id}, wf_id={wf_id}"
                )
                return

            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                workflow_status, workflow_prog = workflow_phase_for(
                    task_name, status, workflow_info.get("task_progress")
                    or task_info.get("progress"))
                # Update the workflow status
                workflow_info["status"] = workflow_status
                workflow_info["progress"] = workflow_prog
                logger.debug(f"[WFP] Status updated: wf_id={wf_id}, task_id={task_id}, "
                             f"status={workflow_status} -- {domain_event.__dict__}")
                self.update_view_table(wf_id)
            else:
                logger.warning(f"[WFP] Task.StatusUpdated event for unknown workflow: task_id={task_id}, "
                               f"wf_id={wf_id}. Skipping status update.")

    @policy.register(Task.ProgressUpdated)
    def _(self, domain_event: Task.ProgressUpdated,
          process_event: ProcessingEvent) -> None:
        """Handle ProgressUpdated event"""
        task_id = domain_event.originator_id
        progress = domain_event.progress

        task_info = self.resolve_task(task_id)
        if self.skip_remote_shallower(task_id, task_info, "ProgressUpdated"):
            return
        if task_info:
            task_info["progress"] = progress
            wf_id = task_info["workflow_id"]
            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                workflow_info["task_progress"] = progress
                logger.debug(f"[WFP] (Task) Progress updated: wf_id={wf_id}, progress={progress} -- {domain_event.__dict__}")
                self.update_view_table(wf_id)
            else:
                logger.warning(f"[WFP] Task.ProgressUpdated event for unknown workflow: task_id={task_id}, "
                               f"wf_id={wf_id}. Skipping progress update.")

    @retry_on_database_conflict(max_retries=DATABASE_CONFLICT_MAX_RETRIES)
    def update_view_table(self, wf_id: UUID) -> None:
        """Update the view table with new workflow status, progress, user, and group."""
        # Defensive check: ensure workflow exists in our dictionary
        if wf_id not in self.workflows:
            logger.warning(f"[WFP] Cannot update view table for unknown workflow: wf_id={wf_id}")
            return

        workflow_info = self.workflows[wf_id]
        # Determine the main user-facing task name
        main_task_name = self._determine_main_task_name(wf_id)

        def write(session):
            # Locked (where the database supports it) until the commit, so a
            # final state that another process writes meanwhile is not lost.
            existing_row = session.query(WorkflowProgressView).filter_by(
                workflow_id=wf_id).with_for_update().first()
            if self.reconcile_with_stored_row(wf_id, existing_row):
                return
            session.merge(WorkflowProgressView(
                workflow_id=wf_id,
                status=workflow_info["status"],
                progress=workflow_info["progress"],
                user=workflow_info["user"],
                group=workflow_info["group"],
                name=workflow_info["name"],
                task=workflow_info["task"],
                main_task_name=main_task_name,
                start_time=workflow_info["start_time"]))

        write_view_row(f"[WFP] workflow progress {wf_id}", write,
                       commit=not self.projecting_event)
        logger.debug(f"[WFP] Wrote wf progress to view table: wf_id={wf_id} wf_info={workflow_info}")

    def reconcile_with_stored_row(self, wf_id: UUID,
                           existing_row: Optional[WorkflowProgressView]
                           ) -> bool:
        """Reconcile the cached status with the workflow's stored row.

        The handlers set the status an event implies; the stored row decides
        whether it may replace the row's status, for this process and for a
        process that lags behind another one:

        - a final row is not reopened by a later or older event, such as a
          task status or a cancel request that comes after the end;
        - a CANCELLING row is not replaced by a task's phase: the run's last
          steps (cancelling its Slurm jobs, failing its tasks) still report
          statuses while it stops;
        - a CANCELLING workflow that fails is written as CANCELLED.

        A kept row's status and progress replace the cached ones; the
        CANCELLED status replaces the cached FAILED, and is then written.

        Args:
            wf_id (UUID): ID of the workflow.
            existing_row (Optional[WorkflowProgressView]): The workflow's
                current row, if any.

        Returns:
            True if the row is kept as it is; False if the (possibly
            reconciled) cached state is to be written.
        """
        if existing_row is None:
            return False
        workflow_info = self.workflows[wf_id]
        stored, cached = existing_row.status, workflow_info["status"]
        if stored == wfs.CANCELLING and cached == wfs.FAILED:
            logger.debug(f"[WFP] Workflow {wf_id} was cancelling; writing "
                         f"its failure as {wfs.CANCELLED}")
            workflow_info["status"] = wfs.CANCELLED
            return False
        reopens_final = stored in wfs.FINAL and cached not in wfs.FINAL
        hides_cancel = (stored == wfs.CANCELLING
                        and cached not in wfs.FINAL + (wfs.CANCELLING,))
        if not (reopens_final or hides_cancel):
            return False
        logger.debug(f"[WFP] Keeping status {stored} of workflow {wf_id}: "
                     f"not replacing it with {cached}")
        workflow_info["status"] = stored
        workflow_info["progress"] = existing_row.progress
        return True

    def _determine_main_task_name(self, wf_id):
        """Determine the main user-facing task name for a workflow."""
        # Fast path for a listener that has observed the whole workflow.
        in_memory_tasks = [task_info for task_info in self.tasks.values()
                           if task_info.get("workflow_id") == wf_id]
        main_task = first_user_task_name(in_memory_tasks)
        if main_task:
            return main_task

        # A restarted projection does not have the earlier tasks in memory.
        # Rehydrate them from the persisted WorkflowRun task list so an import
        # or completion event cannot erase main_task_name from the view.
        persisted_tasks = []
        workflow = get_tracker_aggregate(wf_id, "Workflow")
        if workflow is not None:
            persisted_tasks = [
                task_info for task_info in (
                    self.resolve_task(task_id) for task_id in workflow.tasks)
                if task_info]
            main_task = first_user_task_name(persisted_tasks)
            if main_task:
                return main_task

        # A run that ends before its analysis task exists (for example when
        # the conversion fails) shows the workflow it was queued for.
        chosen_workflow = first_chosen_workflow(in_memory_tasks + persisted_tasks)
        if chosen_workflow:
            return chosen_workflow

        # Last resort for a projection that cannot read the tracker: the
        # current task, unless it is infrastructure (then there is no name).
        current_task = self.workflows[wf_id].get("task")
        logger.debug(f"[WFP] No user task or chosen workflow for workflow {wf_id}; "
                     f"current task is {current_task}")
        if current_task and not is_infrastructure_task(current_task):
            return current_task
        return None


class JobProgress(ViewProjection):
    cache_names = ("task_to_job", "job_status")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # State tracking
        self.task_to_job = {}  # {task_id: job_id}
        self.job_status = {}   # {job_id: {"status": status, "progress": progress}}

    def resolve_job(self, task_id: UUID) -> Optional[int]:
        """Return the Slurm job of a task, looked up in the tracker if unseen.

        A listener that restarted after the job was registered has not seen the
        JobIdAdded event, so the map in memory is empty for that task. The job
        is then read from the task aggregate (its latest job), like the other
        projections resolve what they did not see.

        Args:
            task_id (UUID): ID of the task the event belongs to.

        Returns:
            The Slurm job ID, or None if the task has no job (or could not be
            read).
        """
        if task_id not in self.task_to_job:
            task_agg = get_tracker_aggregate(task_id, "Task")
            if task_agg is not None and task_agg.job_ids:
                self.task_to_job[task_id] = task_agg.job_ids[-1]
                logger.debug(f"[JP] Resolved job {task_agg.job_ids[-1]} of "
                             f"unseen task {task_id} from the tracker")
            else:
                logger.debug(f"[JP] Task {task_id} has no known job; "
                             f"event ignored")
        return self.task_to_job.get(task_id)

    def resolve_job_state(self, job_id: int, default_status: str) -> dict:
        """Return the status and progress of a job, from the view if unseen.

        Args:
            job_id (int): The Slurm job ID.
            default_status (str): Status to use when the job has no row yet.

        Returns:
            The (cached) ``{"status": ..., "progress": ...}`` of the job.
        """
        if job_id not in self.job_status:
            row = first_view_row(
                lambda session: session.query(JobProgressView).filter_by(
                    slurm_job_id=job_id).first(),
                f"[JP] Job {job_id}")
            self.job_status[job_id] = (
                {"status": row.status, "progress": row.progress} if row
                else {"status": default_status, "progress": None})
        return self.job_status[job_id]

    @singledispatchmethod
    def policy(self, domain_event: Any, process_event: ProcessingEvent) -> None:
        """Default policy"""

    @policy.register(Task.JobIdAdded)
    def _(self, domain_event: Task.JobIdAdded,
          process_event: ProcessingEvent) -> None:
        """Handle JobIdAdded event"""
        job_id = domain_event.job_id
        task_id = domain_event.originator_id

        # Track task to job mapping
        self.task_to_job[task_id] = job_id
        logger.debug(f"[JP] JobId added: job_id={job_id}, task_id={task_id} -- {domain_event.__dict__}")

    @policy.register(Task.StatusUpdated)
    def _(self, domain_event: Task.StatusUpdated,
          process_event: ProcessingEvent) -> None:
        """Handle StatusUpdated event"""
        task_id = domain_event.originator_id
        status = domain_event.status

        job_id = self.resolve_job(task_id)
        if job_id is not None:
            self.resolve_job_state(job_id, status)["status"] = status

            logger.debug(f"[JP] Status updated: job_id={job_id}, status={status} -- {domain_event.__dict__}")
            # Update view table
            self.update_view_table(job_id)

    @policy.register(Task.ProgressUpdated)
    def _(self, domain_event: Task.ProgressUpdated,
          process_event: ProcessingEvent) -> None:
        """Handle ProgressUpdated event"""
        task_id = domain_event.originator_id
        progress = domain_event.progress

        job_id = self.resolve_job(task_id)
        if job_id is not None:
            self.resolve_job_state(
                job_id, TASK_STATUS_UNKNOWN)["progress"] = progress

            logger.debug(f"[JP] Progress updated: job_id={job_id}, progress={progress} -- {domain_event.__dict__}")
            # Update view table
            self.update_view_table(job_id)

    @retry_on_database_conflict(max_retries=DATABASE_CONFLICT_MAX_RETRIES)
    def update_view_table(self, job_id: int) -> None:
        """Update the view table with new job status and progress information."""
        job_info = self.job_status[job_id]
        write_view_row(
            f"[JP] job progress {job_id}",
            lambda session: session.merge(JobProgressView(
                slurm_job_id=job_id,
                status=job_info["status"],
                progress=job_info["progress"])),  # merge inserts or updates
            commit=not self.projecting_event)
        logger.debug(f"[JP] Inserted/Updated job progress in view table: job_id={job_id}, "
                     f"status={job_info['status']}, progress={job_info['progress']}")


# @event.listens_for(Engine, "before_cursor_execute")
# def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
#     logger.debug(f"SQL: {statement}")
#     logger.debug(f"Parameters: {parameters}")


class WorkflowAnalytics(ViewProjection):
    cache_names = ("workflows", "tasks")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # State tracking for workflows and tasks
        self.workflows = {}  # {wf_id: {"user": user, "group": group}}
        # {task_id: {"wf_id", "task_name", "task_version", "start_time",
        #            "status", "end_time", "error_type"}}
        self.tasks = {}

    def resolve_workflow(self, wf_id):
        """Look a workflow's user and group up in the tracker when unseen."""
        return resolve_workflow_owner(self.workflows, wf_id)

    def resolve_task(self, task_id):
        """Look a task up when we did not see it added to its workflow.

        A task seen created but not added (another process projected its
        TaskAdded) has no workflow yet, so it is looked up too.
        """
        if self.tasks.get(task_id, {}).get("wf_id") is None:
            task_agg = get_tracker_aggregate(task_id, "Task")
            if task_agg is not None:
                start_time = None
                # Do not close or roll back the producer's event transaction.
                row = first_view_row(
                    lambda session: session.query(TaskExecution).filter_by(
                        task_id=task_id).first(),
                    f"[WFA] Task {task_id}")
                if row:
                    start_time = row.start_time
                self.tasks[task_id] = {
                    "wf_id": task_agg.workflow_id,
                    "task_name": task_agg.task_name,
                    "task_version": task_agg.task_version,
                    "start_time": start_time or task_agg.created_on,
                    # Starting/completing a task does not set aggregate status.
                    # Preserve the projection's valid creation/previous state.
                    "status": task_agg.status or (
                        row.status if row else TASK_STATUS_CREATED)
                }
                if task_agg.workflow_id:
                    self.resolve_workflow(task_agg.workflow_id)
        return self.tasks.get(task_id)

    @singledispatchmethod
    def policy(self, domain_event: Any, process_event: ProcessingEvent) -> None:
        """Default policy"""
        pass

    @policy.register(WorkflowRun.WorkflowInitiated)
    def _(self, domain_event: WorkflowRun.WorkflowInitiated,
          process_event: ProcessingEvent) -> None:
        """Handle WorkflowInitiated event"""
        user = domain_event.user
        group = domain_event.group
        wf_id = domain_event.originator_id

        # Track workflow
        self.workflows[wf_id] = {"user": user, "group": group}
        logger.debug(f"[WFA] Workflow initiated: wf_id={wf_id}, user={user}, group={group} -- {domain_event.__dict__}")

    @policy.register(WorkflowRun.TaskAdded)
    def _(self, domain_event: WorkflowRun.TaskAdded,
          process_event: ProcessingEvent) -> None:
        """Handle TaskAdded event"""
        task_id = domain_event.task_id
        wf_id = domain_event.originator_id

        # Add workflow ID to the existing task information
        task_info = self.resolve_task(task_id)
        if task_info:
            task_info["wf_id"] = wf_id
        logger.debug(f"[WFA] Task added: task_id={task_id}, wf_id={wf_id} -- {domain_event.__dict__}")
        if task_info:
            self.update_view_table(task_id)

    @policy.register(Task.TaskCreated)
    def _(self, domain_event: Task.TaskCreated,
          process_event: ProcessingEvent) -> None:
        """Handle TaskCreated event"""
        task_id = domain_event.originator_id
        task_name = domain_event.task_name
        task_version = domain_event.task_version
        timestamp_created = domain_event.timestamp

        # Track task creation details
        if task_id not in self.tasks:
            self.tasks[task_id] = {}
        task_info = self.tasks[task_id]
        task_info.update({
            # Known now: another process may project the TaskAdded event.
            "wf_id": domain_event.workflow_id,
            "task_name": task_name,
            "task_version": task_version,
            "start_time": timestamp_created,
            "status": TASK_STATUS_CREATED
        })
        logger.debug(f"[WFA] Task created: task_id={task_id}, task_name={task_name}, "
                     f"timestamp={timestamp_created} -- {domain_event.__dict__}")
        self.update_view_table(task_id)

    @policy.register(Task.TaskStarted)
    def _(self, domain_event: Task.TaskStarted,
          process_event: ProcessingEvent) -> None:
        """Record the actual task start instead of only its creation time."""
        task_id = domain_event.originator_id
        task_info = self.resolve_task(task_id)
        if task_info:
            task_info["start_time"] = domain_event.timestamp
            logger.debug(
                         f"[WFA] Task started: task_id={task_id}, "
                         f"start_time={domain_event.timestamp} -- "
                         f"{domain_event.__dict__}"
            )
            self.update_view_table(task_id)

    @policy.register(Task.StatusUpdated)
    def _(self, domain_event: Task.StatusUpdated,
          process_event: ProcessingEvent) -> None:
        """Handle StatusUpdated event"""
        task_id = domain_event.originator_id
        status = domain_event.status

        # Update task with status
        task_info = self.resolve_task(task_id)
        if task_info:
            task_info["status"] = status
            logger.debug(f"[WFA] Task status updated: task_id={task_id}, status={status} -- {domain_event.__dict__}")
            self.update_view_table(task_id)

    @policy.register(Task.TaskCompleted)
    def _(self, domain_event: Task.TaskCompleted,
          process_event: ProcessingEvent) -> None:
        """Handle TaskCompleted event"""
        task_id = domain_event.originator_id
        timestamp_completed = domain_event.timestamp

        # Update task with end time
        task_info = self.resolve_task(task_id)
        if task_info:
            task_info["end_time"] = timestamp_completed
            logger.debug(f"[WFA] Task completed: task_id={task_id}, end_time={timestamp_completed} -- {domain_event.__dict__}")
            self.update_view_table(task_id)

    @policy.register(Task.TaskFailed)
    def _(self, domain_event: Task.TaskFailed,
          process_event: ProcessingEvent) -> None:
        """Handle TaskFailed event"""
        task_id = domain_event.originator_id
        timestamp_failed = domain_event.timestamp
        error_message = domain_event.error_message

        # Update task with end time and error message
        task_info = self.resolve_task(task_id)
        if task_info:
            task_info["end_time"] = timestamp_failed
            task_info["error_type"] = error_message
            logger.debug(f"[WFA] Task failed: task_id={task_id}, end_time={timestamp_failed}, "
                         f"error={error_message} -- {domain_event.__dict__}")
            self.update_view_table(task_id)

    @retry_on_database_conflict(max_retries=DATABASE_CONFLICT_MAX_RETRIES)
    def update_view_table(self, task_id: UUID) -> None:
        """Update the view table with new task execution information."""
        task_info = self.resolve_task(task_id)
        if not task_info:
            return  # Skip if task information is incomplete

        wf_id = task_info.get("wf_id")
        user_id = None
        group_id = None

        # Retrieve user and group from workflow
        if wf_id:
            workflow_info = self.resolve_workflow(wf_id)
            if workflow_info:
                user_id = workflow_info["user"]
                group_id = workflow_info["group"]
            else:
                logger.warning(f"[WFA] Owner of workflow {wf_id} unknown; "
                               f"task {task_id} is stored without user/group")

        def write(session):
            existing_task = session.query(TaskExecution).filter_by(task_id=task_id).first()
            logger.debug(f"Existing: {existing_task}. vs info {task_info}")
            if existing_task:
                # Update existing task execution record
                existing_task.task_name = task_info.get("task_name", existing_task.task_name)
                existing_task.task_version = task_info.get("task_version", existing_task.task_version)
                existing_task.user_id = user_id
                existing_task.group_id = group_id
                existing_task.status = task_info.get("status", existing_task.status)
                existing_task.start_time = task_info.get("start_time", existing_task.start_time)
                existing_task.end_time = task_info.get("end_time", existing_task.end_time)
                existing_task.error_type = task_info.get("error_type", existing_task.error_type)
            else:
                # Create a new task execution record
                session.add(TaskExecution(
                    task_id=task_id,
                    task_name=task_info.get("task_name"),
                    task_version=task_info.get("task_version"),
                    user_id=user_id,
                    group_id=group_id,
                    status=task_info.get("status"),
                    start_time=task_info.get("start_time"),
                    end_time=task_info.get("end_time"),
                    error_type=task_info.get("error_type")))

        write_view_row(f"[WFA] task execution {task_id}", write,
                       commit=not self.projecting_event)
        logger.debug(f"[WFA] Updated/Inserted task execution into view table: task_id={task_id}, "
                     f"task_name={task_info.get('task_name')}")

    def get_task_counts(self, user=None, group=None):
        """Retrieve task execution counts grouped by task name and version.

        Args:
            user (int, optional): The user ID to filter by.
            group (int, optional): The group ID to filter by.

        Returns:
            Dictionary of task names and versions to counts.
        """
        with EngineManager.get_session() as session:
            query = session.query(
                TaskExecution.task_name,
                TaskExecution.task_version,
                func.count(TaskExecution.task_name)
            ).group_by(TaskExecution.task_name, TaskExecution.task_version)

            if user is not None:
                query = query.filter_by(user_id=user)

            if group is not None:
                query = query.filter_by(group_id=group)

            task_counts = query.all()
            result = {
                (task_name, task_version): count
                for task_name, task_version, count in task_counts
            }
            logger.debug(f"[WFA] Retrieved task counts: {result}")
            return result

    def get_average_task_duration(self, user=None, group=None):
        """Retrieve the average task duration grouped by task name and version.

        Args:
            user (int, optional): The user ID to filter by.
            group (int, optional): The group ID to filter by.

        Returns:
            Dictionary of task names and versions to average duration (in seconds).
        """
        with EngineManager.get_session() as session:
            query = session.query(
                TaskExecution.task_name,
                TaskExecution.task_version,
                func.avg(
                    func.extract('epoch', TaskExecution.end_time) - func.extract('epoch', TaskExecution.start_time)
                ).label('avg_duration')
            ).filter(TaskExecution.end_time.isnot(None))  # Only include completed tasks
            query = query.group_by(TaskExecution.task_name, TaskExecution.task_version)

            if user is not None:
                query = query.filter_by(user_id=user)

            if group is not None:
                query = query.filter_by(group_id=group)

            task_durations = query.all()
            result = {
                (task_name, task_version): avg_duration
                for task_name, task_version, avg_duration in task_durations
            }
            logger.debug(f"[WFA] Retrieved average task durations: {result}")
            return result

    def get_task_failures(self, user=None, group=None):
        """Retrieve tasks that failed, grouped by task name and version.

        Args:
            user (int, optional): The user ID to filter by.
            group (int, optional): The group ID to filter by.

        Returns:
            Dictionary of task names and versions to lists of failure reasons.
        """
        with EngineManager.get_session() as session:
            query = session.query(
                TaskExecution.task_name,
                TaskExecution.task_version,
                TaskExecution.error_type
            ).filter(TaskExecution.error_type.isnot(None))  # Only include failed tasks
            query = query.group_by(TaskExecution.task_name, TaskExecution.task_version, TaskExecution.error_type)

            if user is not None:
                query = query.filter_by(user_id=user)

            if group is not None:
                query = query.filter_by(group_id=group)

            task_failures = query.all()
            result = {}
            for task_name, task_version, error_type in task_failures:
                key = (task_name, task_version)
                if key not in result:
                    result[key] = []
                result[key].append(error_type)

            logger.debug(f"[WFA] Retrieved task failures: {result}")
            return result

    def get_task_usage_over_time(self, task_name, user=None, group=None):
        """Retrieve task usage over time for a specific task.

        Args:
            task_name (str): The name of the task to filter by.
            user (int, optional): The user ID to filter by.
            group (int, optional): The group ID to filter by.

        Returns:
            Dictionary mapping date to the count of task executions on that date.
        """
        with EngineManager.get_session() as session:
            query = session.query(
                func.date(TaskExecution.start_time),
                func.count(TaskExecution.task_name)
            ).filter(TaskExecution.task_name == task_name)
            query = query.group_by(func.date(TaskExecution.start_time))

            if user is not None:
                query = query.filter_by(user_id=user)

            if group is not None:
                query = query.filter_by(group_id=group)

            usage_over_time = query.all()
            result = {
                date: count
                for date, count in usage_over_time
            }
            logger.debug(f"[WFA] Retrieved task usage over time for {task_name}: {result}")
            return result
