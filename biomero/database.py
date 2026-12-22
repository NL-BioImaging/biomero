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
    Column,
    Integer,
    String,
    DateTime,
    Text,
    event,
    inspect,
    insert,
    or_,
    select,
    update,
)
from sqlalchemy.orm import sessionmaker, declarative_base, scoped_session
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.exc import (
    DBAPIError, OperationalError, IntegrityError, ProgrammingError)
from biomero.cluster_load import (
    CLUSTER_SNAPSHOT_PAYLOAD_VERSION, ClusterSnapshot)
from biomero.constants import DATABASE_CONFLICT_DEFAULT_RETRIES, slurm_env
import json
import os
import threading
import time
import warnings
import random
import weakref
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, TypeVar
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
            (e.g., "cellexpansion" instead of "SLURM_Get_Results.py"). Empty
            while a run has neither an analysis task nor a chosen workflow.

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

        Migration warning:
            Any schema change (columns, types, constraints, indexes)
            must be captured in a new Alembic revision and applied to
            the DB.

                PowerShell (Windows):
                        $env:SQLALCHEMY_URL = \
                            'postgresql+psycopg2://USER:PASS@HOST:5432/DB'
                        cd biomero/biomero
                        alembic -c migrations/alembic.ini revision \
                            --autogenerate -m "explain change"

                        Bash (Linux/macOS):
                                export SQLALCHEMY_URL= \
                                    postgresql+psycopg2://USER:PASS@HOST:5432/DB
                        cd biomero/biomero
                        alembic -c migrations/alembic.ini revision \
                            --autogenerate -m "explain change"

                Alternatively run upgrade:
                        alembic -c migrations/alembic.ini upgrade head

                        Notes:
                                - Version table: alembic_version_biomero
                                - Only BIOMERO tables are included via env.py
                                    include_object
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
    

class ClusterSnapshotCache(Base):
    """
    SQLAlchemy model for the 'biomero_cluster_snapshot' table: a cache.

    One row (``id`` is always 1) holds the latest cluster check, shared by
    all sessions. The table is safe to drop: the next read finds no row and
    one new check is made. The columns are fixed; the content is a versioned
    JSON payload, and a reader skips a payload version it does not know. Do
    not add Alembic revisions for it.

    Attributes:
        id (Integer): Always ``CLUSTER_SNAPSHOT_ROW_ID``.
        checked_at (DateTime, optional): When the payload was stored (UTC,
            naive). None marks the row stale (a change event), or that no
            check was stored yet.
        claimed_at (DateTime, optional): When a session claimed the refresh
            that is still running (UTC, naive); None when none is.
        payload_version (Integer): Version of the payload layout.
        payload (Text, optional): The ``ClusterSnapshot`` as JSON.
    """
    __tablename__ = 'biomero_cluster_snapshot'

    id = Column(Integer, primary_key=True, autoincrement=False)
    checked_at = Column(DateTime, nullable=True)
    claimed_at = Column(DateTime, nullable=True)
    payload_version = Column(Integer, nullable=False)
    payload = Column(Text, nullable=True)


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


# ------------------- Cluster check cache (one row) ------------------------ #

CLUSTER_SNAPSHOT_ROW_ID = 1
_T = TypeVar("_T")


def _utc_naive(moment: Optional[datetime]) -> datetime:
    """Return ``moment`` (default: now) as a naive UTC datetime."""
    if moment is None:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _utc_aware(moment: Optional[datetime]) -> Optional[datetime]:
    """Return a stored naive UTC datetime as timezone-aware."""
    return None if moment is None else moment.replace(tzinfo=timezone.utc)


def _with_snapshot_table(session, operation: Callable[[], _T],
                         default: _T, create_missing: bool) -> _T:
    """Run ``operation``; a dropped cache table is not an error.

    The table is a cache that may be dropped on a running system. When the
    operation fails and the table is indeed missing, a reader gets
    ``default``; a writer creates the table and runs the operation again.

    Args:
        session: The SQLAlchemy session.
        operation (Callable[[], _T]): The database work; ends its own
            transaction.
        default (_T): The result when the table is missing and may not be
            created.
        create_missing (bool): Whether to create the table when missing.

    Returns:
        _T: The result of the operation, or ``default``.

    Raises:
        DBAPIError: Any other database error.
    """
    try:
        return operation()
    except (OperationalError, ProgrammingError):
        session.rollback()
        bind = session.get_bind()
        if inspect(bind).has_table(ClusterSnapshotCache.__tablename__):
            raise
        if not create_missing:
            return default
        logger.info("Creating the missing cluster check cache table")
        ClusterSnapshotCache.__table__.create(bind, checkfirst=True)
        return operation()


def read_cluster_snapshot(session, max_age: Optional[float] = None,
                          now: Optional[datetime] = None
                          ) -> Optional[ClusterSnapshot]:
    """Read the stored cluster check.

    Ends the session's transaction, so the next read sees new data.

    Args:
        session: A SQLAlchemy session on the tracking database.
        max_age (Optional[float]): Seconds after which the snapshot counts
            as stale. None: only a marked row is stale.
        now (Optional[datetime]): The current time (for tests).

    Returns:
        Optional[ClusterSnapshot]: The latest stored check, with ``stale``
            set. None when there is no row, the table is missing, or the
            payload is of an unknown version or unreadable.
    """
    def read() -> Optional[ClusterSnapshot]:
        row = session.execute(
            select(ClusterSnapshotCache).where(
                ClusterSnapshotCache.id == CLUSTER_SNAPSHOT_ROW_ID)
        ).scalar_one_or_none()
        if row is None or row.payload is None:
            return None
        if row.payload_version != CLUSTER_SNAPSHOT_PAYLOAD_VERSION:
            logger.debug(f"Ignoring cluster snapshot payload version "
                         f"{row.payload_version}")
            return None
        try:
            snapshot = ClusterSnapshot.from_payload(json.loads(row.payload))
        except (ValueError, KeyError, TypeError, AttributeError):
            logger.warning("Ignoring an unreadable cluster snapshot payload")
            return None
        stale = row.checked_at is None or (
            max_age is not None
            and _utc_naive(now) - row.checked_at > timedelta(seconds=max_age))
        return snapshot._replace(stale=stale)

    try:
        return _with_snapshot_table(session, read, None, False)
    finally:
        session.rollback()


def cluster_refresh_claimed_at(session) -> Optional[datetime]:
    """Return when the running refresh was claimed.

    Args:
        session: A SQLAlchemy session on the tracking database.

    Returns:
        Optional[datetime]: The claim time (UTC), or None when no refresh is
            claimed or the table is missing.
    """
    def read() -> Optional[datetime]:
        return _utc_aware(session.execute(
            select(ClusterSnapshotCache.claimed_at).where(
                ClusterSnapshotCache.id == CLUSTER_SNAPSHOT_ROW_ID)
        ).scalar_one_or_none())

    try:
        return _with_snapshot_table(session, read, None, False)
    finally:
        session.rollback()


def claim_cluster_snapshot_refresh(session, min_age: float,
                                   claim_ttl: float,
                                   now: Optional[datetime] = None) -> bool:
    """Claim the right to refresh the stored cluster check.

    One atomic conditional update, so of all sessions that ask at the same
    time exactly one gets True. A claim is given when the stored check is
    older than ``min_age`` or marked stale, and no refresh is running. The
    claim ends when a snapshot is stored, or after ``claim_ttl`` (a refresh
    that never answered). Creates the table when it is missing.

    Args:
        session: A SQLAlchemy session on the tracking database.
        min_age (float): Seconds a stored check stays fresh.
        claim_ttl (float): Seconds after which an unanswered claim may be
            taken over. It must be longer than the check can take (the
            check timeout plus a start margin), or a second session takes
            over a check that is still running.
        now (Optional[datetime]): The current time (for tests).

    Returns:
        bool: True for the one caller that must now run the check.
    """
    moment = _utc_naive(now)
    ttl = claim_ttl
    table = ClusterSnapshotCache

    def claim() -> bool:
        claimed = session.execute(
            update(table).where(
                table.id == CLUSTER_SNAPSHOT_ROW_ID,
                or_(table.checked_at.is_(None),
                    table.checked_at <= moment - timedelta(seconds=min_age)),
                or_(table.claimed_at.is_(None),
                    table.claimed_at <= moment - timedelta(seconds=ttl)),
            ).values(claimed_at=moment)).rowcount
        if claimed:
            session.commit()
            return True
        exists = session.execute(select(table.id).where(
            table.id == CLUSTER_SNAPSHOT_ROW_ID)).first()
        if exists:
            session.rollback()
            return False
        try:
            session.execute(insert(table).values(
                id=CLUSTER_SNAPSHOT_ROW_ID, claimed_at=moment,
                payload_version=CLUSTER_SNAPSHOT_PAYLOAD_VERSION))
            session.commit()
            return True
        except IntegrityError:
            # Another session created the row, and so claimed first.
            session.rollback()
            return False

    return _with_snapshot_table(session, claim, False, True)


def store_cluster_snapshot(session, snapshot: ClusterSnapshot,
                           now: Optional[datetime] = None) -> None:
    """Store the latest cluster check and end any claim.

    Creates the table when it is missing, and the row when it is not there.

    Args:
        session: A SQLAlchemy session on the tracking database.
        snapshot (ClusterSnapshot): The check to store.
        now (Optional[datetime]): The current time (for tests).
    """
    values = dict(
        checked_at=_utc_naive(now), claimed_at=None,
        payload_version=CLUSTER_SNAPSHOT_PAYLOAD_VERSION,
        payload=json.dumps(snapshot.to_payload()))
    table = ClusterSnapshotCache

    def store() -> None:
        def update_row() -> int:
            return session.execute(update(table).where(
                table.id == CLUSTER_SNAPSHOT_ROW_ID).values(**values)
            ).rowcount

        if not update_row():
            try:
                session.execute(insert(table).values(
                    id=CLUSTER_SNAPSHOT_ROW_ID, **values))
            except IntegrityError:
                # Another session created the row first: update it.
                session.rollback()
                update_row()
        session.commit()

    _with_snapshot_table(session, store, None, True)


def mark_cluster_snapshot_stale(session) -> None:
    """Mark the stored check stale after a change event.

    The next claim succeeds even inside the interval, while the last answer
    stays readable. Triggers during a running refresh collapse into it (the
    claim is not touched); the result stored at its end replaces the mark,
    so a change that happened during the refresh is covered only by the next
    interval. Nothing happens when there is no row or table.

    Args:
        session: A SQLAlchemy session on the tracking database.
    """
    def mark() -> None:
        session.execute(update(ClusterSnapshotCache).where(
            ClusterSnapshotCache.id == CLUSTER_SNAPSHOT_ROW_ID
        ).values(checked_at=None))
        session.commit()

    _with_snapshot_table(session, mark, None, False)
