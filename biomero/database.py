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
from eventsourcing.utils import get_topic, clear_topic_cache
import logging
from sqlalchemy import (
    create_engine,
    Boolean,
    Column,
    Integer,
    JSON,
    String,
    DateTime,
    event,
    inspect,
)
from sqlalchemy.orm import Session, sessionmaker, declarative_base, scoped_session
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.exc import DBAPIError, OperationalError, IntegrityError
from biomero.constants import (
    CLUSTER_STATUS_REFRESH_MIN_AGE_SECONDS, CLUSTER_STATUS_STALE_INTERVALS,
    DATABASE_CONFLICT_DEFAULT_RETRIES, slurm_env)
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, NamedTuple, Optional
import os
import threading
import time
import warnings
import random
import weakref
from contextlib import contextmanager
from functools import wraps

# Import EventSourcing exceptions
try:
    from eventsourcing.persistence import IntegrityError as EventSourcingIntegrityError
    from eventsourcing.persistence import OperationalError as EventSourcingOperationalError
except ImportError:
    # Fallback for older versions
    EventSourcingIntegrityError = None
    EventSourcingOperationalError = None

logger = logging.getLogger(__name__)

# --------------------- CONCURRENCY HELPERS ---------------------------- #

# Messages (lowercase) of database errors that are concurrency conflicts, and
# so worth retrying.
RETRYABLE_CONFLICT_MESSAGES = (
    "unique constraint",
    "duplicate key",
    "concurrent update",
    "transaction is aborted",
    "deadlock detected",
)

# Messages (lowercase) of permanent data validation errors: never retried.
NON_RETRYABLE_ERROR_MESSAGES = (
    "not null constraint",
    "null value in column",
    "cannot be null",
)


def conflict_exception_types() -> tuple:
    """Return the exception types that may be a database conflict."""
    exception_types = [IntegrityError, OperationalError]
    if EventSourcingIntegrityError:
        exception_types.append(EventSourcingIntegrityError)
    if EventSourcingOperationalError:
        exception_types.append(EventSourcingOperationalError)
    return tuple(exception_types)


def is_eventsourcing_error(error: Exception) -> bool:
    """Whether an error comes from the event sourcing persistence layer.

    Those are always concurrency conflicts (newer versions may have empty
    messages) and never data validation errors.
    """
    eventsourcing_types = tuple(
        error_type for error_type in
        (EventSourcingIntegrityError, EventSourcingOperationalError)
        if error_type)
    return isinstance(error, eventsourcing_types)


def is_retryable_conflict(error: Exception) -> bool:
    """Whether a database error is a concurrency conflict worth retrying.

    Args:
        error (Exception): The exception raised by the database operation.

    Returns:
        False for permanent data validation errors, True for an event
        sourcing error or a message that names a known conflict.
    """
    message = str(error).lower()
    # For EventSourcing exceptions, also check the underlying cause
    if getattr(error, "__cause__", None):
        message += " " + str(error.__cause__).lower()
    if any(text in message for text in NON_RETRYABLE_ERROR_MESSAGES):
        logger.debug(f"Non-retryable data validation error: {error}")
        return False
    return (is_eventsourcing_error(error)
            or any(text in message for text in RETRYABLE_CONFLICT_MESSAGES))


def describe_error(error: Exception) -> str:
    """Return an error's full type name and message, for the log.

    Event sourcing raises some conflicts without a message, so the message
    alone can be empty.

    Args:
        error (Exception): The exception to describe.

    Returns:
        The description, e.g. ``"eventsourcing.persistence.IntegrityError: "``.
    """
    error_type = type(error)
    return f"{error_type.__module__}.{error_type.__qualname__}: {error}"


def backoff_delay(attempt: int, base_delay: float, max_delay: float) -> float:
    """Return the exponential backoff, with jitter, before the next attempt."""
    return min(base_delay * (2 ** attempt) + random.uniform(0, 0.1), max_delay)


def retry_on_database_conflict(
        max_retries=DATABASE_CONFLICT_DEFAULT_RETRIES,
        base_delay=0.1, max_delay=5.0):
    """Decorator to retry database operations on concurrency conflicts.

    Args:
        max_retries: Maximum number of retry attempts
        base_delay: Base delay between retries in seconds
        max_delay: Maximum delay between retries in seconds
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except conflict_exception_types() as error:
                    last_exception = error
                    if (attempt == max_retries
                            or not is_retryable_conflict(error)):
                        break
                    delay = backoff_delay(attempt, base_delay, max_delay)
                    logger.warning(
                        f"Database conflict on attempt {attempt + 1}/{max_retries + 1}: "
                        f"{describe_error(error)}. "
                        f"Retrying in {delay:.2f}s..."
                    )
                    time.sleep(delay)
                    try:
                        EngineManager.rollback()
                    except Exception as rollback_error:
                        logger.warning(f"Rollback before retry failed: "
                                       f"{rollback_error}")

            # All retries exhausted, raise the last exception
            logger.error(f"Database operation failed after {attempt + 1} attempts (max {max_retries + 1}): "
                         f"{describe_error(last_exception)}")
            raise last_exception

        return wrapper
    return decorator


@contextmanager
def database_transaction(isolation_level=None):
    """Context manager for database transactions with proper error handling.
    
    Args:
        isolation_level: SQLAlchemy isolation level (e.g., 'READ_COMMITTED', 'SERIALIZABLE')
    """
    # Don't manage session lifecycle here - let the scoped session handle it
    # Just provide transaction boundaries and error handling
    try:
        # Set isolation level if specified
        if isolation_level:
            session = EngineManager.get_session()
            session.connection(execution_options={'isolation_level': isolation_level})
            
        yield
        
        # Commit if we reach this point
        EngineManager.commit()
        
    except Exception as e:
        try:
            EngineManager.rollback()
            logger.debug(f"Transaction rolled back due to: {e}")
        except Exception as rollback_error:
            logger.error(f"Error during rollback: {rollback_error}")
        raise


# --------------------- VIEWS DB tables/classes ---------------------------- #

# Base class for declarative class definitions
Base = declarative_base()

# Set to True when Base.metadata.create_all created any tables in this process
CREATED_ANY_TABLES = False


class JobView(Base):
    """
    SQLAlchemy model for the 'biomero_job_view' table.

    Attributes:
        slurm_job_id (Integer): The unique identifier for the Slurm job.
        user (Integer): The ID of the user who submitted the job.
        group (Integer): The group ID associated with the job.
        task_id (UUID): The unique identifier for the biomero task

    Note: Schema changes are handled via event sourcing system rebuild.
    Use SlurmClient.initialize_analytics_system(reset_tables=True) to
    apply changes.
    """
    __tablename__ = 'biomero_job_view'

    slurm_job_id = Column(Integer, primary_key=True)
    user = Column(Integer, nullable=False)
    group = Column(Integer, nullable=False)
    task_id = Column(PGUUID(as_uuid=True))
    

class JobProgressView(Base):
    """
    SQLAlchemy model for the 'biomero_job_progress_view' table.

    Attributes:
        slurm_job_id (Integer): The unique identifier for the Slurm job.
        status (String): The current status of the Slurm job.
        progress (String, optional): The progress status of the Slurm job.

    Note: Schema changes are handled via event sourcing system rebuild.
    Use SlurmClient.initialize_analytics_system(reset_tables=True) to
    apply changes.
    """
    __tablename__ = 'biomero_job_progress_view'

    slurm_job_id = Column(Integer, primary_key=True)
    status = Column(String, nullable=False)
    progress = Column(String, nullable=True)


class WorkflowProgressView(Base):
    """
    SQLAlchemy model for the 'workflow_progress_view' table.

    Attributes:
        workflow_id (PGUUID): The unique identifier for the workflow
            (primary key).
        status (String, optional): The current status of the workflow.
        progress (String, optional): The progress status of the workflow.
        user (String, optional): The user who initiated the workflow.
        group (String, optional): The group associated with the workflow.
        name (String, optional): The name of the workflow
        task (String, optional): The current task being executed
        main_task_name (String, optional): The main user-facing workflow task
            (e.g., "cellexpansion" instead of "SLURM_Get_Results.py")

    Note: Schema changes are handled via event sourcing system rebuild.
    Use SlurmClient.initialize_analytics_system(reset_tables=True) to
    apply changes.
    """
    __tablename__ = 'biomero_workflow_progress_view'

    workflow_id = Column(PGUUID(as_uuid=True), primary_key=True)
    status = Column(String, nullable=True)
    progress = Column(String, nullable=True)
    user = Column(Integer, nullable=True)
    group = Column(Integer, nullable=True)
    name = Column(String, nullable=True)
    task = Column(String, nullable=True)
    main_task_name = Column(String, nullable=True)
    start_time = Column(DateTime, nullable=False)
    
    
class TaskExecution(Base):
    """
    SQLAlchemy model for the 'biomero_task_execution' table.

    Attributes:
        task_id (PGUUID): The unique identifier for the task.
        task_name (String): The name of the task.
        task_version (String): The version of the task.
        user_id (Integer, optional): The ID of the user who initiated the task.
        group_id (Integer, optional): The group ID associated with the task.
        status (String): The current status of the task.
        start_time (DateTime): The time when the task started.
        end_time (DateTime, optional): The time when the task ended.
        error_type (String, optional): Type of error encountered during
            execution, if any.

    Note: Schema changes are handled via event sourcing system rebuild.
    Use SlurmClient.initialize_analytics_system(reset_tables=True) to
    apply changes.
    """
    __tablename__ = 'biomero_task_execution'

    task_id = Column(PGUUID(as_uuid=True), primary_key=True)
    task_name = Column(String, nullable=False)
    task_version = Column(String)
    user_id = Column(Integer, nullable=True)
    group_id = Column(Integer, nullable=True)
    status = Column(String, nullable=False)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=True)
    error_type = Column(String, nullable=True)


class ClusterStatusRecord(Base):
    """SQLAlchemy model for the 'biomero_cluster_status' table.

    The latest check of the Slurm cluster, in a single row (``id`` 1) that
    the worker overwrites on every check. It is not built from events, so a
    view rebuild (``reset_tables``) leaves it alone. Times are UTC without
    time zone, like the other tables.

    Attributes:
        id (Integer): Always ``CLUSTER_STATUS_RECORD_ID``.
        reachable (Boolean): Whether the cluster answered over SSH.
        checked_at (DateTime): When the check started.
        workflow_versions (JSON): Installed versions per workflow, newest
            first; empty when the cluster was not reachable.
        queue_load (JSON, optional): ``QueueLoad.as_dict()``, or null when it
            could not be read.
        refresh_requested_at (DateTime, optional): When a reader last asked
            for a check before the interval is up. Only readers write it.
    """
    __tablename__ = 'biomero_cluster_status'

    id = Column(Integer, primary_key=True)
    reachable = Column(Boolean, nullable=False)
    checked_at = Column(DateTime, nullable=False)
    workflow_versions = Column(JSON, nullable=False)
    queue_load = Column(JSON, nullable=True)
    refresh_requested_at = Column(DateTime, nullable=True)


class ClusterStatusHistory(Base):
    """SQLAlchemy model for the 'biomero_cluster_status_history' table.

    One row per cluster check, kept for ``cluster_status_retention_days``,
    for charts of the queue load over time. The installed versions are left
    out: they rarely change and are large.

    Attributes:
        id (Integer): Row number.
        checked_at (DateTime): When the check started (UTC, indexed).
        reachable (Boolean): Whether the cluster answered over SSH.
        queue_load (JSON, optional): ``QueueLoad.as_dict()``, or null.
    """
    __tablename__ = 'biomero_cluster_status_history'

    id = Column(Integer, primary_key=True, autoincrement=True)
    checked_at = Column(DateTime, nullable=False, index=True)
    reachable = Column(Boolean, nullable=False)
    queue_load = Column(JSON, nullable=True)


# The cluster status table holds a single row with this ID.
CLUSTER_STATUS_RECORD_ID = 1


class ClusterStatus(NamedTuple):
    """A check of the Slurm cluster, as stored in the tracking database.

    Attributes:
        reachable (bool): Whether the cluster answered over SSH.
        checked_at (datetime): When the check started, in UTC.
        workflow_versions (Dict[str, List[str]]): Installed versions per
            workflow, newest first.
        queue_load (Optional[Dict[str, Any]]): ``QueueLoad.as_dict()``, or
            None when it could not be read.
        refresh_requested_at (Optional[datetime]): When a reader last asked
            for an early check, in UTC.
    """

    reachable: bool
    checked_at: datetime
    workflow_versions: Dict[str, List[str]]
    queue_load: Optional[Dict[str, Any]]
    refresh_requested_at: Optional[datetime] = None


def _utc_now() -> datetime:
    """Return the current time in UTC, with time zone."""
    return datetime.now(timezone.utc)


def _as_stored_time(moment: datetime) -> datetime:
    """Return a UTC time as the tables store it: without time zone."""
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def _as_utc(stored: Optional[datetime]) -> Optional[datetime]:
    """Return a stored time (UTC without time zone) with its time zone."""
    return stored.replace(tzinfo=timezone.utc) if stored else None


def read_cluster_status(session: Session) -> Optional[ClusterStatus]:
    """Read the latest cluster status.

    Readers without the table (a worker of an older release never created
    it) get None, like readers before the first check.

    Args:
        session (Session): A session on the tracking database.

    Returns:
        Optional[ClusterStatus]: The latest status, or None if there is none.
    """
    table_name = ClusterStatusRecord.__tablename__
    if not inspect(session.get_bind()).has_table(table_name):
        logger.debug(f"No {table_name} table: no cluster status stored yet")
        return None
    record = session.get(ClusterStatusRecord, CLUSTER_STATUS_RECORD_ID)
    if record is None or record.checked_at is None:
        logger.debug("No cluster status stored yet")
        return None
    return ClusterStatus(
        reachable=record.reachable,
        checked_at=_as_utc(record.checked_at),
        workflow_versions=record.workflow_versions or {},
        queue_load=record.queue_load,
        refresh_requested_at=_as_utc(record.refresh_requested_at))


def store_cluster_status(session: Session, status: ClusterStatus,
                         retention_days: int) -> None:
    """Store a cluster check as the latest status and in the history.

    A pending refresh request is kept: a reader may have asked for another
    check while this one ran. History rows older than ``retention_days`` are
    removed; with 0 no history is kept.

    Args:
        session (Session): A session on the tracking database.
        status (ClusterStatus): The check to store.
        retention_days (int): How many days of history to keep.
    """
    checked_at = _as_stored_time(status.checked_at)
    record = session.get(ClusterStatusRecord, CLUSTER_STATUS_RECORD_ID)
    if record is None:
        record = ClusterStatusRecord(id=CLUSTER_STATUS_RECORD_ID)
        session.add(record)
    record.reachable = status.reachable
    record.checked_at = checked_at
    record.workflow_versions = status.workflow_versions
    record.queue_load = status.queue_load
    if retention_days > 0:
        session.add(ClusterStatusHistory(
            checked_at=checked_at, reachable=status.reachable,
            queue_load=status.queue_load))
    removed = session.query(ClusterStatusHistory).filter(
        ClusterStatusHistory.checked_at
        < checked_at - timedelta(days=max(retention_days, 0))
    ).delete(synchronize_session=False)
    session.commit()
    logger.debug(f"Stored the cluster status of {checked_at:%Y-%m-%d %H:%M:%S} UTC; "
                 f"removed {removed} history rows older than {retention_days} days")


def request_cluster_status_refresh(
        session: Session,
        min_age_seconds: int = CLUSTER_STATUS_REFRESH_MIN_AGE_SECONDS) -> bool:
    """Ask the worker to check the cluster before its interval is up.

    The request is ignored while the stored status is younger than
    ``min_age_seconds``, so repeated requests cannot hammer the cluster, and
    when nothing is stored yet (the worker then checks on its own).

    Args:
        session (Session): A session on the tracking database.
        min_age_seconds (int): The minimum age of the stored status.

    Returns:
        bool: True when the request was stored.
    """
    status = read_cluster_status(session)
    if status is None:
        logger.debug("Ignoring a cluster status refresh request: nothing "
                     "stored yet, the worker checks on its own")
        return False
    now = _utc_now()
    age_seconds = (now - status.checked_at).total_seconds()
    if age_seconds < min_age_seconds:
        logger.debug(f"Ignoring a cluster status refresh request: the status "
                     f"is only {age_seconds:.0f}s old")
        return False
    record = session.get(ClusterStatusRecord, CLUSTER_STATUS_RECORD_ID)
    record.refresh_requested_at = _as_stored_time(now)
    session.commit()
    logger.info(f"Requested a cluster status check; the stored status is "
                f"{age_seconds:.0f}s old")
    return True


def cluster_status_is_due(status: Optional[ClusterStatus],
                          interval_seconds: int,
                          now: Optional[datetime] = None) -> bool:
    """Whether the worker should check the cluster now.

    Args:
        status (Optional[ClusterStatus]): The stored status, if any.
        interval_seconds (int): The configured check interval.
        now (Optional[datetime]): The current time (UTC); defaults to now.

    Returns:
        bool: True when nothing is stored, the status is at least one
        interval old, or a refresh was requested after the last check.
    """
    if status is None:
        return True
    now = now or _utc_now()
    if (now - status.checked_at).total_seconds() >= interval_seconds:
        return True
    return bool(status.refresh_requested_at
                and status.refresh_requested_at > status.checked_at)


def cluster_status_is_current(status: Optional[ClusterStatus],
                              interval_seconds: Optional[int],
                              now: Optional[datetime] = None) -> bool:
    """Whether a stored status can be shown instead of a reader's own check.

    It cannot when checks are off, nothing is stored, or the status is older
    than ``CLUSTER_STATUS_STALE_INTERVALS`` intervals (the worker stopped
    checking).

    Args:
        status (Optional[ClusterStatus]): The stored status, if any.
        interval_seconds (Optional[int]): The configured check interval;
            None or 0 when checks are off.
        now (Optional[datetime]): The current time (UTC); defaults to now.

    Returns:
        bool: True when the stored status is recent enough to show.
    """
    if not interval_seconds or status is None:
        return False
    now = now or _utc_now()
    age_seconds = (now - status.checked_at).total_seconds()
    return age_seconds <= CLUSTER_STATUS_STALE_INTERVALS * interval_seconds


# Listen for SQLAlchemy actually creating one or more tables via create_all
@event.listens_for(Base.metadata, "after_create")
def _receive_after_create(target, connection, tables, **kw):
    global CREATED_ANY_TABLES
    if tables:
        CREATED_ANY_TABLES = True
    

class EngineHolder:
    """Identity token of one user of the database engine.

    Users (``SlurmClient`` instances) cannot be compared or hashed by value
    (Fabric connections are equal when their host is), so each owns a token.
    """
    __slots__ = ("__weakref__",)


class EngineManager:
    """
    Manages the SQLAlchemy engine and session lifecycle.

    Class Attributes:
        _engine: The SQLAlchemy engine used to connect to the database.
        _scoped_session_topic: The topic of the scoped session.
        _session: The scoped session used for database operations.
        _holders: The live ``EngineHolder`` tokens that acquired the engine.
            Weakly referenced, so a holder that is garbage collected without
            releasing does not keep the engine alive.
    """
    _engine = None
    _scoped_session_topic = None
    _session = None
    _holders = weakref.WeakSet()
    _holders_lock = threading.Lock()

    @classmethod
    def acquire(cls, holder: EngineHolder, sqlalchemy_url: str = None) -> str:
        """Create the scoped session for ``holder`` and register it as a user.

        Creating the engine and registering the holder happen under one lock,
        so a holder that exits meanwhile cannot dispose an engine that this
        one is about to use.

        Args:
            holder (EngineHolder): The token of the new user.
            sqlalchemy_url (str, optional): The SQLAlchemy database URL; see
                ``create_scoped_session``.

        Returns:
            str: The topic of the scoped session adapter class.
        """
        with cls._holders_lock:
            topic = cls.create_scoped_session(sqlalchemy_url=sqlalchemy_url)
            cls._holders.add(holder)
            return topic

    @classmethod
    def release(cls, holder: EngineHolder):
        """Unregister ``holder``; dispose the engine with the last holder.

        While other holders remain (the workflow supervisor runs several
        clients), only this thread's session is removed. Deciding and
        disposing happen under the lock of ``acquire``. Releasing a holder
        twice, or one that never acquired, is harmless.

        Args:
            holder (EngineHolder): The token of the user that is done.
        """
        with cls._holders_lock:
            cls._holders.discard(holder)
            if cls._holders:
                logger.debug("Other holders use the database engine; "
                             "releasing only this thread's session")
                cls.remove_session()
            else:
                cls.close_engine()
        
    @classmethod
    def _create_tables(cls):
        """Create the view tables that do not exist yet, and detect fresh installs.

        Concurrent starts can race here, and the loser's DDL may fail although
        the tables exist afterwards. That is the only failure tolerated: after
        a database error, every table must exist, otherwise the original error
        (wrong URL, bad credentials, missing privileges, failed DDL) is raised.
        """
        try:
            Base.metadata.create_all(cls._engine)
        except DBAPIError as create_error:
            try:
                existing = inspect(cls._engine)
                missing = [name for name in Base.metadata.tables
                           if not existing.has_table(name)]
            except DBAPIError:
                # The check failed too: report the error that started it.
                raise create_error
            if missing:
                raise
            logger.debug("Lost the race to create the tables; they exist now")

    @classmethod
    def create_scoped_session(cls, sqlalchemy_url: str = None):
        """
        Creates and returns a scoped session for interacting with the
        database.

        If the engine doesn't already exist, it initializes the SQLAlchemy
        engine and sets up the scoped session. The engine and the session are
        set up independently: a long-lived process (such as the workflow
        supervisor) can outlive a session that was removed on the way out of a
        SlurmClient context, and still needs a working session afterwards.

        Args:
            sqlalchemy_url (str, optional): The SQLAlchemy database URL. If
                not provided, the method will retrieve the value from the
                'SQLALCHEMY_URL' environment variable.

        Returns:
            str: The topic of the scoped session adapter class.
        """
        if cls._engine is None:
            # Note, we only allow sqlalchemy eventsourcing module
            if not sqlalchemy_url:
                sqlalchemy_url = os.getenv(slurm_env.SQLALCHEMY_URL)
            # pool_pre_ping detects a stale pooled connection at checkout and
            # replaces it, instead of failing the first statement.
            cls._engine = create_engine(sqlalchemy_url, pool_pre_ping=True)
            try:
                cls._create_tables()
            except Exception:
                # Do not keep an engine whose tables are missing: the next
                # call would skip creating them.
                cls._engine.dispose()
                cls._engine = None
                raise

        if cls._session is None:
            # Create a scoped_session object.
            cls._session = scoped_session(
                sessionmaker(
                    autocommit=False,
                    autoflush=True,
                    bind=cls._engine,
                )
            )

            class MyScopedSessionAdapter:
                def __getattribute__(self, item: str) -> None:
                    return getattr(cls._session, item)

            # Produce the topic of the scoped session adapter class.
            cls._scoped_session_topic = get_topic(MyScopedSessionAdapter)

        return cls._scoped_session_topic

    @classmethod
    def get_session(cls):
        """
        Retrieves the current scoped session, setting one up when needed.

        This is a borrowed, thread-scoped session, not a new owned session.
        Do not use it as a context manager for reads made while an event is
        being processed: Session.__exit__ closes the session and rolls back
        the pending producer event transaction. A block that commits before it
        ends (the views' ``update_view_table``) is safe, because nothing is
        pending when it closes. SlurmClient's outer context releases the
        session when work finishes.

        Returns:
            Session: The SQLAlchemy session for interacting with the database.
        """
        if cls._session is None:
            cls.create_scoped_session()
        return cls._session()
    
    @classmethod
    def commit(cls) -> None:
        """
        Commits the current transaction in the scoped session.

        A failed commit is not retried: it rolled the session back, so a
        second commit would store nothing. Callers redo the whole operation.

        Raises:
            Exception: The database error of the failed commit, after the
                rollback, for the caller (or retry_on_database_conflict) to
                log.
        """
        if cls._session is None:
            logger.debug("No database session to commit")
            return
        try:
            cls._session.commit()
        except Exception:
            # The caller (or retry_on_database_conflict) logs the error.
            cls.rollback()
            raise

    @classmethod
    def rollback(cls):
        """
        Rolls back the current transaction in the scoped session.
        """
        if cls._session is None:
            logger.debug("No database session to roll back")
            return
        try:
            cls._session.rollback()
        except Exception:
            # Force session removal on rollback failure; the error is raised
            # for the caller to log.
            cls._session.remove()
            raise

    @classmethod
    def remove_session(cls):
        """
        Removes the current session from the scoped session registry.

        Safe to call when no session was ever set up, so that it can be used
        for cleanup on any exit path.
        """
        if cls._session is not None:
            cls._session.remove()

    @classmethod
    def safe_commit(cls) -> None:
        """
        Deprecated alias of ``commit()``, kept for existing callers.

        Raises:
            Exception: The database error of the failed commit, after the
                rollback, for the caller to log.
        """
        warnings.warn(
            "EngineManager.safe_commit is deprecated: use EngineManager.commit",
            DeprecationWarning, stacklevel=2)
        cls.commit()

    @classmethod
    def close_engine(cls):
        """
        Closes the database engine and cleans up the session.

    This method disposes of the SQLAlchemy engine, removes the session,
        and resets all associated class attributes to `None`.
        """
        if cls._engine is not None:
            cls._session.remove()
            cls._engine.dispose()
            cls._engine = None
            cls._session = None
            cls._scoped_session_topic = None
            clear_topic_cache()
