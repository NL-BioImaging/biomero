Eventsourcing and Views (Developer)
===================================

This page explains how BIOMERO tracks workflow execution using eventsourcing, and how read models ("views") are maintained and migrated.


Overview
--------

- Event side: domain aggregates emit immutable events and are stored in an event store (via eventsourcing_sqlalchemy).
- View side: lightweight SQLAlchemy models are updated by ProcessApplications that listen to events and persist denormalized rows for fast queries and dashboards.


Event side
----------

- Aggregates: see ``biomero.eventsourcing``
  - ``WorkflowRun`` (create/start/complete/fail; holds list of task IDs)
  - ``Task`` (create/start/complete/fail; adds Slurm job IDs; status/progress; results)
- Application service: ``WorkflowTracker`` orchestrates aggregate lifecycle methods and commits each event in ``save()`` using ``EngineManager``.
- Persistence: the event store is managed by the eventsourcing library.

Environment
~~~~~~~~~~~

- Required env vars:
  - ``PERSISTENCE_MODULE=eventsourcing_sqlalchemy``
  - ``SQLALCHEMY_URL=postgresql+psycopg2://...`` (or sqlite for tests)
- Engine wiring: ``EngineManager.create_scoped_session()`` configures the SQLAlchemy engine/session used both by eventsourcing and the views.

Versioning aggregates
~~~~~~~~~~~~~~~~~~~~~

Stored events are never rewritten, and every install keeps the events of the
release it ran, so a change to events or aggregates must replay all of them.
Prefer a design that needs no change to stored data. When one is unavoidable:

- Never rename or remove an event class, an event attribute, an aggregate
  class or an aggregate attribute: the stored topic names them.
- Add new events and new aggregates instead of changing existing ones.
- Give every new constructor parameter a default, and initialise every new
  aggregate attribute in ``__init__``, so histories written before it still
  replay.
- Use an upcaster (``upcast_vX_vY(state)`` with a bumped ``class_version``, see
  the eventsourcing documentation) only as a last resort.
- Keep ``tests/unit/test_replay_histories.py`` green; see
  `Event history replay`_ below. State in the PR and the release notes what
  changed and whether a downgrade still works.


View side
---------

Views are updated by ProcessApplications that consume events and persist into BIOMERO-owned tables (all start with ``biomero_...``):

- ``biomero.views.JobAccounting`` -> ``biomero_job_view`` (user/group + task_id per Slurm job)
- ``biomero.views.JobProgress`` -> ``biomero_job_progress_view`` (status/progress per Slurm job)
- ``biomero.views.WorkflowProgress`` -> ``biomero_workflow_progress_view`` (status/progress/name/user/group/task)
- ``biomero.views.WorkflowAnalytics`` -> ``biomero_task_execution`` (per-task analytics, timings, failures)

These are standard SQLAlchemy models defined in ``biomero.database``. Schema changes are applied via event sourcing system rebuild.

Cache tables
~~~~~~~~~~~~

Core has no migration tool for cache data, so every table is one of two kinds: a view rebuilt from events, or a cache with fixed columns and a versioned payload that is safe to drop. A cache passes this test: drop it on a running system and nothing is missed.

``biomero_cluster_snapshot`` (``biomero.database.ClusterSnapshotCache``) is a cache. It holds one row (``id`` 1) with the latest cluster health check, shared by all sessions:

- ``checked_at``: when the check was stored; ``NULL`` means stale (a change event) or never stored;
- ``claimed_at``: set by the one session that claimed the running refresh, cleared when the result is stored;
- ``payload_version`` and ``payload``: the ``biomero.cluster_load.ClusterSnapshot`` as JSON (reachable, failure kind, installed versions per workflow, time of the check). A reader that does not know the version, or cannot parse the payload, treats it as no row.

The functions in ``biomero.database`` take a SQLAlchemy session and end its transaction: ``read_cluster_snapshot``, ``claim_cluster_snapshot_refresh`` (one atomic conditional update: exactly one caller wins per interval), ``store_cluster_snapshot``, ``mark_cluster_snapshot_stale`` and ``cluster_refresh_claimed_at``. A dropped table reads as no row, and the claim and the store recreate it. Do not add columns: change the payload version instead.

Callers outside core use ``SlurmClient.read_tracking_database_url()`` (the ``SQLALCHEMY_URL`` environment variable, then ``[ANALYTICS] sqlalchemy_url``) and ``SlurmClient.mark_cluster_check_stale(reason)``, which marks the check stale for a change event, never raises, uses its own short-lived connection and does nothing without a tracking database.

Views run inside the producer's ``save()``, so a view that cannot be updated must not fail the workflow after its event is stored. A database error while looking up or writing a view row (a missing table, a lost connection) is logged as a WARNING with its traceback, the shared session is rolled back, and the view misses that event until it is rebuilt (see below). A write conflict (``IntegrityError`` or a retryable conflict) is still raised so that ``retry_on_database_conflict`` can retry it. The engine uses ``pool_pre_ping`` so that stale pooled connections are replaced at checkout. The tracker's reads in ``is_workflow_finished``, ``is_workflow_cancel_requested`` and ``raise_if_cancel_requested`` are safe to repeat, so they use ``retry_on_database_conflict`` with ``DATABASE_READ_MAX_RETRIES`` and survive a short database restart; the error is raised when the retries are spent, so a cancel is never swallowed. The tracker's write commands keep the shorter conflict retry: replaying a write after a failure inside the same ``save()`` can duplicate events (see biomero#128). The tracker commits each event as soon as it is recorded, inside ``save()`` and before any view runs (``WorkflowTracker._record``). A failed event commit is rolled back and raised before any view ran, so the write command's retry redoes the whole operation and stores the event once; ``claim_launcher_task`` and ``release_launcher_task`` have no retry and raise the error to the supervisor, which then does not hold, or still holds, the claim. A failed commit is never retried on its own: after the rollback a second commit would store nothing and report the changes as stored. Concurrent instances (scripts, batch children, the detached worker) each run their own workflows, so they share no aggregates, but they share the event store: every event takes the next position in one global order, its notification id. On PostgreSQL the event store locks the whole events table for each insert until the commit, so the saves of different workflows queue behind each other; committing the event before the views run keeps that lock short. Each instance also projects the views in-process and records the same tracking rows, so the instances meet there too (see the next paragraph). The command's commit after ``save()`` holds only what the views left in the session, so a failure there is logged as a WARNING and not raised: a retry would store the event a second time.

Every process with a ``SlurmClient`` (scripts, batch children, the detached worker) runs its own copy of the views, and the copies share one tracking position per view. A view projects an event in one transaction with its position, on top of the stored state. It first locks the view's tracking row (``SELECT ... FOR UPDATE``), so a second process waits for the first and then finds the event projected: it skips it and logs that at DEBUG. The view's row writes are flushed and committed once, with the position, so a row is never committed without it. Where the database cannot lock (SQLite, which is for tests only) the process that records its position last loses: event sourcing reports the position as recorded, and the write for that event is rolled back before it skips. A conflict that the database reports while recording, or one for a position that nobody recorded, is still raised, so that ``retry_on_database_conflict`` rolls the session back. A view writes whole rows from what it caches, so its caches are only valid while it projected the previous event itself: when another process projected in between, or the event was skipped, it drops them and looks the state up again (in the tracker or its table). A failed commit of an event is logged as a WARNING and the view misses that event until it is rebuilt. ``WorkflowProgress`` also reads the workflow's row with a lock (where the database supports it) and never replaces a final row (``DONE``, ``FAILED`` or ``CANCELLED``) with a non-final status, whichever event (or replay) would write it. The same check keeps a ``CANCELLING`` row (see below).

Workflow phase and progress
---------------------------

``WorkflowProgress`` derives the workflow status and progress shown to users
from the task that starts or reports a status, with one table
(``biomero.views.workflow_phase_for``) used for both ``TaskStarted`` (no task
status yet) and ``StatusUpdated``:

- ``_SLURM_Image_Transfer.py``: ``TRANSFERRING``, 5%
- ``convert_*`` and ``SLURM_Remote_Conversion.py``: ``CONVERTING``, 25%
- ``SLURM_Get_Results.py``: ``RETRIEVING``, 90%; ``POSTPROCESSING``, 95% when
  that is the reported status
- ``SLURM_Import_Results.py``: ``IMPORTING``, 90%; ``IMPORTED`` as reported,
  90%; ``POSTPROCESSING``, 95% when that is the reported status
- ``SLURM_Run_Workflow.py`` and the batched script: ``RUNNING``, 50%
- any other task (the user's workflow): ``JOB_`` plus the task status, 50%

A task's status moves the workflow through its phases but never ends it: a task
that reports ``FAILED`` or ``CANCELLED`` leaves the phase as it is, and only
``WorkflowCompleted``, ``WorkflowFailed`` and ``CancelRequested`` set ``DONE``,
``FAILED`` and ``CANCELLING``.

A cancel request (``WorkflowRun.CancelRequested``) shows the workflow as
``CANCELLING``, keeping its progress. While it is cancelling, task events do not
change its status, because the run still reports statuses while it stops. If
the run then fails, the workflow shows ``CANCELLED`` instead of ``FAILED``; if
it completes anyway, ``DONE``. A cancel request for a workflow that has already
ended does not change it. ``workflow_status.FINAL`` is ``DONE``, ``FAILED``
and ``CANCELLED``; ``CANCELLING`` is not final, so the detached supervisor
still runs the workflow and its cancel. A batched workflow that runs inline
(not detached) passes the request on to its batches, which stop at their next
step; it then fails and shows ``CANCELLED``.

The progress of a user's workflow task is interpolated between 50% and 90%.
Before 2.9, a ``StatusUpdated`` of ``SLURM_Remote_Conversion.py`` was shown as
``JOB_<status>`` at 50%; it is now ``CONVERTING`` at 25%, as it already was
when the task started. Only rows computed from new events change; replay the
projections (see below) to correct older rows.

The view's ``main_task_name`` is the name users see for the run, never an
infrastructure task (transfer, conversion, launcher or result scripts). It is
the first user task of the workflow, else the first workflow the detached
launcher task was queued for (its ``workflows`` param), else empty. A run
that fails during conversion therefore keeps the workflow name it was queued
for; an inline run that ends before its analysis task has no name here.
Replay the projections to correct older rows.

Rebuilding views (reprojection)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Views are derived data. To catch up an existing progress listener, use the
configured client and invoke the follower, not ``WorkflowTracker`` itself:

.. code-block:: python

    from biomero import SlurmClient, WorkflowTracker

    client = SlurmClient.from_config()
    client.wfProgress.pull_and_process(
        leader_name=WorkflowTracker.__name__, start=1)

The listener's persisted tracking position determines which notifications have
already been processed. This is not a forced rebuild. Do not truncate view
rows alone: retained listener positions can prevent the deleted rows from
being reconstructed. For a full rebuild, use the reset operation below, which
also resets listener tracking. Coordinate it with other database users.

Notes:
- View upserts use ``session.merge(...)`` or primary keys to stay idempotent.
- If you change primary keys or uniqueness, do a one-off cleanup before reprojecting.

Schema changes (views only)
---------------------------

BIOMERO view tables are managed via the event sourcing system rebuild mechanism.
The event store tables are managed by the eventsourcing library.

Typical workflow for view schema changes:

1) Edit SQLAlchemy models in ``biomero.database`` (BIOMERO view tables only).
2) Use the event sourcing rebuild to apply changes:

::

    # In Python code or SLURM Init script:
    client.initialize_analytics_system(reset_tables=True)

This will drop and recreate all view tables with the new schema, then replay
all events to repopulate them with the updated structure.

Metadata maintenance requests
-----------------------------

``biomero.maintenance.MetadataRefresh`` stores administrative metadata-refresh
requests in the same ``WorkflowTracker`` event store. The class stays in core
because every projection of that store resolves an event's class from its stored
topic (the import path of the class); the lifecycle guards, the topics and the
notification scan live with it, while running a request is the processor's job.
Requests are kept separate from
``WorkflowRun`` and ``Task``. These requests do not create analysis projection
rows. The aggregate contains plain options, requester IDs, lifecycle status,
progress counters and a compact final outcome; annotation operations remain in
the scripts layer. Inspect it with ``tracker.repository.get(UUID(request_id))``
and use its aggregate versions for historical replay. The processor discovers
unfinished requests through topic-filtered notifications and retries interrupted
idempotent sweeps. See NL-BIOMERO's developer supervisor documentation for the
execution and recovery policy.

Detached launcher claim and cancellation
----------------------------------------

A detached run is queued as a *launcher task*: a task of a launching script
whose params carry ``constants.LAUNCHER_MARKER``; a script adds it with
``WorkflowTracker.add_launcher_task``. Every reader (views,
provenance, the supervisor) decides with the one rule
``biomero.eventsourcing.is_launcher_task``, and finds the task with
``WorkflowTracker.find_launcher_task(workflow_id)``. The scripts decide what a
launcher records and how a run resumes; the supervisor decides what to run.

A supervisor takes a launcher with ``WorkflowTracker.claim_launcher_task(task_id,
owner)``. The claim is a ``Task.LauncherClaimed`` event appended to the task's
stream, so it is a compare-and-set: when two supervisors read the same
unclaimed task and both claim it, the event store accepts one and the other
call returns ``False``. A claim is valid for
``constants.LAUNCHER_CLAIM_LEASE_SECONDS``; its owner renews it by claiming
again (the processor renews three times per lease), and a claim that is not
renewed can be taken over. The lease is judged against each supervisor's own
clock, so supervisors need clocks that agree to well within the lease; the
position in the event store, not the clock, is what keeps two claims apart. A
supervisor that stops cleanly gives its claim up with
``release_launcher_task``. The claim does not change ``Task.status``. Launchers claimed by 2.9 betas carry the status
``CLAIMED`` and no owner; they still load, the views still ignore that status,
and such a launcher is free to claim.

``WorkflowTracker.request_workflow_cancel(workflow_id, reason)`` records a
``WorkflowRun.CancelRequested`` event. Whoever executes the workflow calls
``raise_if_cancel_requested`` between its steps; that raises
``WorkflowCancelled``, upon which the executor cancels the workflow's Slurm jobs
with ``SlurmClient.cancel_slurm_jobs`` and fails the workflow, which the
progress view then shows as ``CANCELLED`` (see "Workflow phase and progress").
``WorkflowCancelled`` is a ``WorkflowInterrupted``, the base for "stop now"
conditions (an executor that lost its claim raises its own subclass): stage
handlers let any ``WorkflowInterrupted`` pass without failing their task, and
only a cancel makes the executor fail the workflow. It is deliberately not an
``InterruptedError``, which is an ``OSError`` that SSH recovery handlers could
catch.

Callers that cancel a workflow for a user must use
``WorkflowTracker.request_workflow_cancel_for_user``, so the rule lives in one
place: the workflow's own user, or a requester the caller marks as allowed to
cancel for others, may cancel it
(``WorkflowRun.may_be_cancelled_by``, also usable to ask "may this user
cancel?" without writing). The caller establishes who the user is and passes
plain values; user IDs compare as plain numbers because one tracking database
belongs to one deployment. The method returns one of
``constants.cancel_outcome``; its docstring lists them.

The checks and the write run in one ``retry_on_database_conflict``. When the
workflow changes between the read and the write, the event store refuses the
write and the retry reads it again, so a workflow that ended in between is
reported as finished, not as cancelled.

``CancelRequested.requester`` records who asked (the workflow's
``cancel_requested_by``). Internal requests, such as a batched parent passing
its cancel on, use ``request_workflow_cancel``, which applies no rule and
records no requester; events stored before the field existed replay with
``None``.

The method needs only the event store: it works on a tracker without a
``SlurmClient``, views or table creation. Such a tracker projects nothing, so
the progress view shows ``CANCELLING`` only once a process with views stores
its next event (the executor at its next step or poll); until then, read
``cancel_requested`` from the workflow itself.

Resuming reads every task of the workflow once per call, and a run checks for a
cancel once per poll; both are cheap next to a Slurm poll, but are one read per
task for a workflow with very many tasks.

Event history replay
--------------------

Every install keeps the events written by the release it ran, and every later
release must replay them. This is tested with recorded histories, one per
release that changed how events are written, so a change that cannot read an
old history fails in CI instead of in an install.

- ``tests/replay/record_history.py <version>`` installs that release from PyPI
  into a throwaway virtual environment, runs a scenario with the release's own
  ``WorkflowTracker`` and SQLite persistence (no Slurm, no OMERO, nothing
  mocked), and writes ``tests/replay/histories/<version>.json``. The scenario
  has a completed, a failed and a running workflow, tasks with jobs, status,
  progress and results, and whatever else that release supports (storage
  provenance, canonical inputs, a claimed launcher, a cancel request,
  metadata refresh requests); the script discovers these from the release.
- A fixture holds the events in log order (originator ID, version, topic and
  decoded state) and the state the recording release itself sees after
  replaying them: every aggregate, and the rows of the four view tables.
- ``tests/unit/test_replay_histories.py`` loads each fixture into a fresh
  SQLite store and checks, with the current code, that every aggregate
  replays (at every version) to the recorded state, that the views rebuild
  with the recorded rows, and that current operations work on old aggregates:
  completing, failing, cancelling, claiming and extending them.
- Histories are never edited or re-recorded. A fixture is the proof of what a
  release wrote; if a test fails, fix the code so the old history replays
  (new events and attributes only, defaults for new constructor parameters,
  initialised attributes, an upcaster as a last resort), or plan a migration
  and state it in the release notes.
- Each core release records its own history after it is published
  (``python tests/replay/record_history.py <version>``) and commits the
  fixture. A release that changes no event class, aggregate, or the
  persistence libraries it pins, writes the same history as the previous one
  and needs none: 2.0.0 to 2.6.0 write the same events on eventsourcing 9.3,
  2.7.0 to 2.8.3 write them on eventsourcing 9.5, so 2.0.0, 2.8.3 and the
  2.9 prerelease (new events) are recorded. The 2.0.0 and 2.8.3 event streams
  are identical: they differ only in the library versions that wrote them and
  in the ``views.py`` of their era.

Inspecting aggregate history
----------------------------

Notification IDs are global event-log positions. Aggregate versions belong to
one workflow, task or maintenance request; they are not interchangeable.
Workflow and task UUIDs identify separate aggregates.

.. code-block:: python

   from uuid import UUID

   tracker = client.workflowTracker
   notifications = tracker.notification_log.select(start=1, limit=10)
   workflow = tracker.repository.get(UUID(workflow_id))
   previous = tracker.repository.get(UUID(workflow_id), version=8)
   task = tracker.repository.get(workflow.tasks[0])

Use an existing aggregate version when inspecting a real workflow. Tracking
must be enabled and the client must point at the intended persistent store.
Reading an aggregate does not run or resume it. ``TaskCompleted`` records
``result_message`` without necessarily replacing the task's ``status`` field;
inspect lifecycle events as well as status strings.

When comparing detached and inline runs, account for the additional launcher
task. Its claim (``claimed_by``, ``claimed_at``) is coordination state and is not
analysis ``RUNNING``; older 2.9 betas stored the claim as the status ``CLAIMED``.
Remote shallowing adds its own helper task and receipts. These records remain
in history even when excluded from the searchable metadata view. See
:doc:`execution-and-storage` and :doc:`metadata-views`.

Gotchas
-------

- When changing aggregates, keep old events replaying: add, never rename or remove, give new parameters defaults and initialise new attributes (see `Versioning aggregates`_ and `Event history replay`_). Upcasters are a last resort.
- Rebuilding views is safe and preferred over complex data migrations.
- The rebuild process drops tables, so there will be brief downtime during the operation.

View table migrations
---------------------

Only the BIOMERO view tables are migrated with Alembic (``biomero/migrations``,
version table ``alembic_version_biomero``). The eventsourcing tables are
library-managed: do not add Alembic migrations for them. A startup runner
upgrades the view tables on boot and uses a Postgres advisory lock. To adopt an
existing schema once, set ``BIOMERO_ALLOW_AUTO_STAMP=1``.
