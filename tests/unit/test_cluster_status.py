"""The stored cluster status: record, history, refresh requests and checks."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import logging

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from biomero.constants import (
    CLUSTER_STATUS_REFRESH_MIN_AGE_SECONDS, CLUSTER_STATUS_STALE_INTERVALS)
from biomero.database import (
    Base, EngineManager, ClusterStatus, ClusterStatusHistory, ClusterStatusRecord,
    cluster_status_is_current, cluster_status_is_due, read_cluster_status,
    request_cluster_status_refresh, store_cluster_status)
from biomero.slurm_client import (
    ClusterStatusSettings, PartitionLoad, QueueLoad, SlurmClient)

INTERVAL_SECONDS = 60
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
VERSIONS = {"cellpose": ["v1.4.0", "v1.3.0"], "stardist": []}
LOAD_DICT = {"cpu": {"partition": "normal"}, "gpu": None, "gres": []}


def status_at(checked_at, reachable=True, refresh_requested_at=None):
    """A cluster status checked at the given time."""
    return ClusterStatus(reachable=reachable, checked_at=checked_at,
                         workflow_versions=VERSIONS if reachable else {},
                         queue_load=LOAD_DICT if reachable else None,
                         refresh_requested_at=refresh_requested_at)


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'status.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as session:
        yield session


def history_times(session):
    return [row.checked_at for row in
            session.query(ClusterStatusHistory).order_by(
                ClusterStatusHistory.checked_at)]


# --- record and history ----------------------------------------------------

def test_stored_status_reads_back_in_utc(session):
    store_cluster_status(session, status_at(NOW), retention_days=30)

    assert read_cluster_status(session) == status_at(NOW)


def test_nothing_is_read_before_the_first_check(session):
    assert read_cluster_status(session) is None


def test_nothing_is_read_without_the_table(tmp_path):
    """A worker of an older release never created the table."""
    engine = create_engine(f"sqlite:///{(tmp_path / 'old.sqlite').as_posix()}")
    with Session(engine) as session:
        assert read_cluster_status(session) is None
    engine.dispose()


def test_a_new_check_overwrites_the_status_and_keeps_a_refresh_request(
        session):
    store_cluster_status(session, status_at(NOW), retention_days=30)
    record = session.get(ClusterStatusRecord, 1)
    record.refresh_requested_at = (NOW + timedelta(seconds=30)).replace(
        tzinfo=None)
    session.commit()

    store_cluster_status(session, status_at(NOW + timedelta(seconds=20),
                                            reachable=False),
                         retention_days=30)

    status = read_cluster_status(session)
    assert status.reachable is False
    assert status.workflow_versions == {}
    assert status.refresh_requested_at == NOW + timedelta(seconds=30)
    assert session.query(ClusterStatusRecord).count() == 1


def test_history_keeps_checks_within_the_retention(session):
    for days_ago in (10, 3, 0):
        store_cluster_status(session, status_at(NOW - timedelta(days=days_ago)),
                             retention_days=5)

    assert history_times(session) == [
        (NOW - timedelta(days=3)).replace(tzinfo=None), NOW.replace(tzinfo=None)]


def test_zero_retention_keeps_no_history(session):
    store_cluster_status(session, status_at(NOW - timedelta(minutes=1)),
                         retention_days=5)

    store_cluster_status(session, status_at(NOW), retention_days=0)

    assert history_times(session) == []
    assert read_cluster_status(session).checked_at == NOW


# --- refresh requests ------------------------------------------------------

def test_refresh_request_is_stored_for_an_older_status(session):
    old = datetime.now(timezone.utc) - timedelta(
        seconds=CLUSTER_STATUS_REFRESH_MIN_AGE_SECONDS + 5)
    store_cluster_status(session, status_at(old), retention_days=0)

    assert request_cluster_status_refresh(session) is True

    status = read_cluster_status(session)
    assert status.refresh_requested_at > status.checked_at
    assert cluster_status_is_due(status, INTERVAL_SECONDS)


def test_refresh_request_is_ignored_for_a_fresh_status(session):
    store_cluster_status(session, status_at(datetime.now(timezone.utc)),
                         retention_days=0)

    assert request_cluster_status_refresh(session) is False
    assert read_cluster_status(session).refresh_requested_at is None


def test_refresh_request_is_ignored_before_the_first_check(session):
    assert request_cluster_status_refresh(session) is False
    assert session.query(ClusterStatusRecord).count() == 0


# --- due and current -------------------------------------------------------

@pytest.mark.parametrize("status, due", [
    (None, True),
    (status_at(NOW - timedelta(seconds=INTERVAL_SECONDS - 1)), False),
    (status_at(NOW - timedelta(seconds=INTERVAL_SECONDS)), True),
    (status_at(NOW - timedelta(seconds=5),
               refresh_requested_at=NOW - timedelta(seconds=1)), True),
    (status_at(NOW - timedelta(seconds=5),
               refresh_requested_at=NOW - timedelta(seconds=9)), False),
])
def test_a_check_is_due_when_old_missing_or_requested(status, due):
    assert cluster_status_is_due(status, INTERVAL_SECONDS, now=NOW) is due


STALE_SECONDS = CLUSTER_STATUS_STALE_INTERVALS * INTERVAL_SECONDS


@pytest.mark.parametrize("status, interval, current", [
    (status_at(NOW - timedelta(seconds=STALE_SECONDS)), INTERVAL_SECONDS, True),
    (status_at(NOW - timedelta(seconds=STALE_SECONDS + 1)), INTERVAL_SECONDS,
     False),
    (status_at(NOW), None, False),
    (status_at(NOW), 0, False),
    (None, INTERVAL_SECONDS, False),
])
def test_a_status_is_current_within_a_few_intervals(status, interval,
                                                    current):
    assert cluster_status_is_current(status, interval, now=NOW) is current


# --- checking the cluster --------------------------------------------------

@pytest.fixture
def status_client(session):
    """A client that answers, with two workflows and a queue load."""
    client = SimpleNamespace(
        _ECHO_CMD=SlurmClient._ECHO_CMD,
        sqlalchemy_url="sqlite://", _engine_token=object(),
        run=lambda *args, **kwargs: SimpleNamespace(ok=True),
        get_all_image_versions_and_data_files=lambda: (VERSIONS, ["data"]),
        get_queue_load=lambda: QueueLoad(
            cpu=PartitionLoad("normal", True, 1, 2, 3, 4, 5), gpu=None,
            gres=[]))
    for name in ("refresh_cluster_status_if_due", "check_cluster_status",
                 "_cluster_answers", "_log_cluster_status"):
        # Bind the real methods (static ones too) to this stand-in client.
        setattr(client, name, SlurmClient.__dict__[name].__get__(client))
    with patch("biomero.slurm_client.EngineManager.get_session",
               return_value=session), \
            patch("biomero.slurm_client.EngineManager.acquire"):
        yield client


ON = ClusterStatusSettings(interval_seconds=INTERVAL_SECONDS, retention_days=30)


def test_refresh_checks_and_stores_when_due(status_client, session):
    assert status_client.refresh_cluster_status_if_due(ON) is True

    status = read_cluster_status(session)
    assert status.reachable is True
    assert status.workflow_versions == VERSIONS
    assert status.queue_load["cpu"]["partition"] == "normal"
    assert status.queue_load["gres"] == []
    assert len(history_times(session)) == 1


def test_refresh_does_nothing_when_off(status_client, session):
    off = ClusterStatusSettings(interval_seconds=None, retention_days=30)

    assert status_client.refresh_cluster_status_if_due(off) is False
    assert read_cluster_status(session) is None


def test_refresh_does_not_check_a_recent_status(status_client, session):
    store_cluster_status(session, status_at(datetime.now(timezone.utc),
                                            reachable=False),
                         retention_days=30)
    status_client.run = lambda *args, **kwargs: pytest.fail("checked")

    assert status_client.refresh_cluster_status_if_due(ON) is False
    assert read_cluster_status(session).reachable is False


def test_unreachable_cluster_is_stored_without_reading_more(status_client,
                                                            session):
    def refuse(*args, **kwargs):
        raise OSError("connection refused")
    status_client.run = refuse
    status_client.get_all_image_versions_and_data_files = (
        lambda: pytest.fail("listed versions"))

    assert status_client.refresh_cluster_status_if_due(ON) is True

    status = read_cluster_status(session)
    assert status.reachable is False
    assert status.workflow_versions == {}
    assert status.queue_load is None


def test_a_queue_load_that_cannot_be_read_keeps_the_versions(status_client,
                                                             session):
    def fail():
        raise OSError("squeue failed")
    status_client.get_queue_load = fail

    status_client.refresh_cluster_status_if_due(ON)

    status = read_cluster_status(session)
    assert status.reachable is True
    assert status.workflow_versions == VERSIONS
    assert status.queue_load is None


def failing_store(session, *args):
    """Store a row that cannot be flushed: the session needs a rollback."""
    session.add(ClusterStatusHistory(checked_at=None, reachable=True))
    session.flush()


def test_a_round_after_a_failed_store_works_again(status_client, session):
    with patch("biomero.slurm_client.store_cluster_status",
               side_effect=failing_store):
        with pytest.raises(IntegrityError):
            status_client.refresh_cluster_status_if_due(ON)

    # Without a rollback, every later round fails with PendingRollbackError.
    assert status_client.refresh_cluster_status_if_due(ON) is True
    assert read_cluster_status(session).reachable is True


def test_a_cluster_that_became_unreachable_is_logged_as_warning(
        status_client, session, caplog):
    store_cluster_status(session, status_at(NOW - timedelta(hours=1)),
                         retention_days=0)

    def refuse(*args, **kwargs):
        raise OSError("connection refused")
    status_client.run = refuse

    with caplog.at_level(logging.DEBUG, logger="biomero.slurm_client"):
        status_client.refresh_cluster_status_if_due(ON)

    assert [record.levelno for record in caplog.records
            if "Checked the Slurm cluster" in record.message] == [
        logging.WARNING]


def test_refresh_needs_the_tracking_database(status_client):
    status_client.sqlalchemy_url = None

    with pytest.raises(ValueError, match="tracking database"):
        status_client.refresh_cluster_status_if_due(ON)


def test_a_config_only_client_stores_an_offline_cluster(slurm_client,
                                                        tmp_path):
    """A long-running caller creates its client without contacting the
    cluster, so the first check already stores the outage."""
    url = f"sqlite:///{(tmp_path / 'tracking.sqlite').as_posix()}"
    slurm_client.sqlalchemy_url = url
    try:
        with patch.object(SlurmClient, "run",
                          side_effect=OSError("connection refused")):
            assert slurm_client.refresh_cluster_status_if_due(ON) is True
        engine = create_engine(url)
        with Session(engine) as session:
            assert read_cluster_status(session).reachable is False
        engine.dispose()
    finally:
        EngineManager.release(slurm_client._engine_token)


def test_reachability_is_checked_once_without_ssh_recovery(slurm_client):
    """validate() would retry for the whole SSH recovery window."""
    with patch.object(SlurmClient, "run",
                      side_effect=OSError("timed out")) as run, \
            patch.object(SlurmClient, "run_read_only") as run_read_only:
        assert slurm_client._cluster_answers() is False
    run.assert_called_once()
    run_read_only.assert_not_called()


@pytest.fixture
def slurm_client():
    with patch("biomero.slurm_client.SlurmClient.validate"), \
            patch("biomero.slurm_client.SlurmClient.init_workflows"), \
            patch("biomero.slurm_client.SlurmClient.get_or_create_github_session"):
        yield SlurmClient("localhost", config_only=True,
                          ssh_recovery_timeout=0)
