# -*- coding: utf-8 -*-
# Copyright 2026 Torec Luik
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
"""The lightweight cluster check: client, stored snapshot and settings."""
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from invoke.runners import Result
from paramiko import AuthenticationException
from paramiko.ssh_exception import NoValidConnectionsError
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from biomero import ssh_recovery
from biomero.cluster_load import (
    CLUSTER_SNAPSHOT_PAYLOAD_VERSION, FAILURE_AUTHENTICATION, FAILURE_OTHER,
    FAILURE_UNREACHABLE, ClusterSnapshot)
from biomero.constants import slurm_env
from biomero.database import (
    Base, ClusterSnapshotCache, claim_cluster_snapshot_refresh,
    cluster_refresh_claimed_at, mark_cluster_snapshot_stale,
    read_cluster_snapshot, store_cluster_snapshot)
from biomero.slurm_client import SlurmClient

from .test_slurm_client import slurm_configparser_factory  # noqa: F401,F811

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def _snapshot(reachable=True, failure=None, versions=None, checked_at=NOW):
    return ClusterSnapshot(
        reachable=reachable, failure=failure,
        versions={"cellpose": ["v1.10.0", "v1.9.0"]}
        if versions is None else versions,
        checked_at=checked_at)


# --- ClusterSnapshot ---------------------------------------------------------

def test_snapshot_payload_roundtrip():
    snapshot = _snapshot(reachable=False, failure=FAILURE_UNREACHABLE,
                         versions={})
    restored = ClusterSnapshot.from_payload(snapshot.to_payload())
    assert restored == snapshot
    json.dumps(snapshot.to_payload())


def test_snapshot_payload_has_no_raw_error_text():
    payload = _snapshot(reachable=False, failure=FAILURE_OTHER).to_payload()
    assert set(payload) == {"reachable", "failure", "versions", "checked_at"}


# --- scope(timeout) ----------------------------------------------------------

def test_scope_timeout_can_only_shorten_the_window():
    client = SimpleNamespace(ssh_recovery_timeout=900)
    with ssh_recovery.scope(client, timeout=10) as state:
        assert state.timeout == 10
    with ssh_recovery.scope(client, timeout=5000) as state:
        assert state.timeout == 900
    with ssh_recovery.scope(client) as state:
        assert state.timeout == 900


def test_nested_scope_timeout_joins_the_outer_window():
    client = SimpleNamespace(ssh_recovery_timeout=900)
    with ssh_recovery.scope(client, timeout=10) as outer:
        with ssh_recovery.scope(client, timeout=3) as inner:
            assert inner is outer
            assert inner.timeout == 10


# --- check_cluster -----------------------------------------------------------

@pytest.fixture
def cluster_client():
    """A client without image resolution and with a mocked connection."""
    with patch('biomero.slurm_client.Connection.create_session'), \
            patch('biomero.slurm_client.Connection.open'), \
            patch('biomero.slurm_client.Connection.put'), \
            patch('biomero.slurm_client.SlurmClient.generic_descriptor_from_github'
                  ) as github:
        client = SlurmClient(
            "localhost", 8022, "slurm", config_only=True,
            remote_shallow_zarr=False, ssh_recovery_timeout=900,
            slurm_model_paths={"cellpose": "cellpose", "imagej": "imagej"},
            slurm_model_repos={"cellpose": "https://x", "imagej": "https://y"},
            resolve_workflow_images=False)
        client.github_calls = github
        yield client


def _ok(stdout=""):
    return Result(stdout=stdout, exited=0)


def test_without_image_resolution_no_descriptor_is_looked_up(cluster_client):
    cluster_client.github_calls.assert_not_called()
    assert cluster_client.slurm_model_images == {}


def test_check_cluster_reports_versions_newest_first(cluster_client):
    listing = ("v1.9.0\nv1.10.0\nv1.2.0\n--split--\nv2.0.0\nlatest\n"
               "--split--\ndata-a\n")
    with patch.object(SlurmClient, "run",
                      side_effect=[_ok(" "), _ok(listing)]) as run:
        snapshot = cluster_client.check_cluster(timeout=5)

    assert snapshot.reachable is True
    assert snapshot.failure is None
    assert snapshot.versions == {
        "cellpose": ["v1.10.0", "v1.9.0", "v1.2.0"],
        "imagej": ["v2.0.0", "latest"]}
    assert abs((datetime.now(timezone.utc) - snapshot.checked_at
                ).total_seconds()) < 5
    assert run.call_count == 2


def test_check_cluster_hides_the_remote_output_on_every_run(cluster_client):
    listing = "v1.0\n--split--\nv2.0\n--split--\ndata-a\n"
    with patch.object(SlurmClient, "run",
                      side_effect=[_ok(" "), _ok(listing)]) as run:
        cluster_client.check_cluster(timeout=5)

    assert run.call_count == 2
    for call in run.call_args_list:
        assert call.kwargs.get("hide") is True


def test_check_cluster_prints_nothing_to_stdout(cluster_client, capfd):
    """A real invoke runner, as Fabric uses, echoes unless ``hide`` is set."""
    import sys
    from invoke import Context
    outputs = iter([" ", "v1.0\n--split--\nv2.0\n--split--\ndata-a\n"])

    def local_run(command, **kwargs):
        text = next(outputs)
        return Context().run(
            f'"{sys.executable}" -c "import sys; sys.stdout.write('
            f'{text!r})"', in_stream=False, **kwargs)

    with patch.object(SlurmClient, "run", side_effect=local_run):
        snapshot = cluster_client.check_cluster(timeout=5)

    assert snapshot.reachable is True
    assert snapshot.versions["cellpose"] == ["v1.0"]
    assert capfd.readouterr().out == ""


def test_check_cluster_failing_transport_ends_within_the_limit(
        cluster_client):
    error = NoValidConnectionsError({("localhost", 22): ConnectionRefusedError()})
    started = time.monotonic()
    with patch.object(SlurmClient, "run", side_effect=error) as run:
        snapshot = cluster_client.check_cluster(timeout=1)
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert run.call_count >= 1
    assert snapshot.reachable is False
    assert snapshot.failure == FAILURE_UNREACHABLE
    assert snapshot.versions == {}


def test_check_cluster_slow_first_attempt_still_ends_within_the_limit(
        cluster_client):
    """The limit covers the whole check, not only the window after a failure."""
    def slow_failure(*args, **kwargs):
        time.sleep(0.6)
        raise ConnectionResetError("lost")

    started = time.monotonic()
    with patch.object(SlurmClient, "run", side_effect=slow_failure):
        snapshot = cluster_client.check_cluster(timeout=1)

    assert time.monotonic() - started < 1.5
    assert snapshot.failure == FAILURE_UNREACHABLE


def test_check_cluster_authentication_failure_is_not_retried(cluster_client):
    started = time.monotonic()
    with patch.object(
            SlurmClient, "run",
            side_effect=AuthenticationException("bad key")) as run:
        snapshot = cluster_client.check_cluster(timeout=10)

    assert time.monotonic() - started < 1.0
    assert run.call_count == 1
    assert snapshot.reachable is False
    assert snapshot.failure == FAILURE_AUTHENTICATION


def test_check_cluster_other_failure_keeps_no_raw_text(cluster_client):
    with patch.object(SlurmClient, "run",
                      side_effect=ValueError("secret /path detail")):
        snapshot = cluster_client.check_cluster(timeout=5)

    assert snapshot.reachable is False
    assert snapshot.failure == FAILURE_OTHER
    assert "secret" not in json.dumps(snapshot.to_payload())


def test_check_cluster_listing_failure_is_not_reachable(cluster_client):
    with patch.object(
            SlurmClient, "run",
            side_effect=[_ok(" "), Result(stdout="", stderr="boom",
                                          exited=2)]):
        snapshot = cluster_client.check_cluster(timeout=5)

    assert snapshot.reachable is False
    assert snapshot.failure == FAILURE_OTHER


def test_check_cluster_does_not_use_the_recovery_window(cluster_client):
    """A client with a long window still gives up at the check's limit."""
    assert cluster_client.ssh_recovery_timeout == 900
    with patch.object(SlurmClient, "run", side_effect=EOFError("lost")):
        started = time.monotonic()
        cluster_client.check_cluster(timeout=1)
    assert time.monotonic() - started < 2.0
    # and the client's own setting is untouched afterwards
    assert cluster_client.ssh_recovery_timeout == 900


def test_check_cluster_bounds_both_commands_with_a_timeout(cluster_client):
    with patch.object(SlurmClient, "run",
                      side_effect=[_ok(" "), _ok("v1.0.0\n--split--\n\n"
                                                  "--split--\n")]) as run:
        cluster_client.check_cluster(timeout=5)

    timeouts = [call.kwargs.get("timeout") for call in run.call_args_list]
    assert len(timeouts) == 2
    assert all(0 < value <= 5 for value in timeouts)


def test_lost_connection_during_the_listing_is_unreachable(cluster_client):
    from invoke.exceptions import UnexpectedExit
    lost = UnexpectedExit(Result(stdout="", exited=-1))
    with patch.object(SlurmClient, "run",
                      side_effect=[_ok(" "), lost, lost, lost, lost]):
        snapshot = cluster_client.check_cluster(timeout=1)

    assert snapshot.failure == FAILURE_UNREACHABLE


def test_check_cluster_logs_the_outcome(cluster_client, caplog):
    with caplog.at_level(logging.INFO, logger="biomero.slurm_client"):
        with patch.object(SlurmClient, "run",
                          side_effect=[_ok(" "), _ok("--split--\n--split--\n")]):
            cluster_client.check_cluster(timeout=5)

    assert "Cluster check: reachable in" in caplog.text


def test_scope_gives_a_client_without_recovery_the_limit():
    client = SimpleNamespace(ssh_recovery_timeout=0)
    with ssh_recovery.scope(client, timeout=10) as state:
        assert state.timeout == 10


# --- the stored row ----------------------------------------------------------

@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'cache.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(engine):
    factory = sessionmaker(bind=engine)
    opened = []

    def make():
        opened.append(factory())
        return opened[-1]

    yield make
    for session in opened:
        session.close()


def test_the_cache_table_has_fixed_columns():
    assert ClusterSnapshotCache.__tablename__ == "biomero_cluster_snapshot"
    assert set(ClusterSnapshotCache.__table__.columns.keys()) == {
        "id", "checked_at", "claimed_at", "payload_version", "payload"}


def test_read_without_a_row_is_none(sessions):
    assert read_cluster_snapshot(sessions()) is None


def test_store_then_read_from_another_session(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    snapshot = read_cluster_snapshot(sessions(), now=NOW)

    assert snapshot == _snapshot()
    assert snapshot.stale is False


def test_store_replaces_the_row(sessions, engine):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    store_cluster_snapshot(
        sessions(), _snapshot(reachable=False, failure=FAILURE_UNREACHABLE,
                              versions={}), now=NOW)

    with engine.connect() as connection:
        rows = connection.execute(
            text("select count(*) from biomero_cluster_snapshot")).scalar()
    assert rows == 1
    assert read_cluster_snapshot(sessions()).reachable is False


def test_read_flags_an_old_snapshot_as_stale(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    fresh = read_cluster_snapshot(
        sessions(), max_age=60, now=NOW + timedelta(seconds=59))
    old = read_cluster_snapshot(
        sessions(), max_age=60, now=NOW + timedelta(seconds=61))

    assert fresh.stale is False
    assert old.stale is True
    assert old.reachable is True


def test_claim_goes_to_exactly_one_of_two_sessions(sessions):
    first, second = sessions(), sessions()

    assert claim_cluster_snapshot_refresh(first, 60, 60, now=NOW) is True
    assert claim_cluster_snapshot_refresh(second, 60, 60, now=NOW) is False
    assert claim_cluster_snapshot_refresh(second, 60, 60, now=NOW + timedelta(seconds=30)) is False
    assert cluster_refresh_claimed_at(second) == NOW


def test_claim_on_an_existing_row_goes_to_exactly_one(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    later = NOW + timedelta(seconds=61)

    results = [claim_cluster_snapshot_refresh(sessions(), 60, 60, now=later)
               for _ in range(3)]

    assert results == [True, False, False]


def test_no_claim_while_the_stored_check_is_fresh(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW + timedelta(seconds=59)) is False
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW + timedelta(seconds=61)) is True


def test_an_unanswered_claim_expires_after_the_claim_time(sessions):
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW) is True

    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW + timedelta(seconds=59)) is False
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW + timedelta(seconds=61)) is True
    assert claim_cluster_snapshot_refresh(
        sessions(), 60, 5,
        now=NOW + timedelta(seconds=67)) is True


def test_store_ends_the_claim(sessions):
    claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW)
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    assert cluster_refresh_claimed_at(sessions()) is None


def test_mark_stale_allows_one_new_claim_inside_the_interval(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    soon = NOW + timedelta(seconds=5)

    mark_cluster_snapshot_stale(sessions())
    marked = read_cluster_snapshot(sessions(), max_age=60, now=soon)

    assert marked.stale is True
    # the last answer is still there for readers that need one
    assert marked.reachable is True
    # repeated triggers collapse into one refresh under one claim
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=soon) is True
    mark_cluster_snapshot_stale(sessions())
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=soon) is False


def test_store_after_stale_makes_the_snapshot_fresh_again(sessions):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    mark_cluster_snapshot_stale(sessions())
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    assert read_cluster_snapshot(
        sessions(), max_age=60, now=NOW).stale is False


def test_mark_stale_without_a_row_is_harmless(sessions):
    mark_cluster_snapshot_stale(sessions())
    assert read_cluster_snapshot(sessions()) is None


def test_dropped_table_reads_as_no_row_and_is_recreated(sessions, engine):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    ClusterSnapshotCache.__table__.drop(engine)

    assert read_cluster_snapshot(sessions()) is None
    mark_cluster_snapshot_stale(sessions())
    assert cluster_refresh_claimed_at(sessions()) is None
    assert claim_cluster_snapshot_refresh(sessions(), 60, 60, now=NOW) is True
    assert inspect(engine).has_table("biomero_cluster_snapshot")


def test_store_recreates_a_dropped_table(sessions, engine):
    ClusterSnapshotCache.__table__.drop(engine)

    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)

    assert read_cluster_snapshot(sessions()) == _snapshot()


def test_unknown_payload_version_reads_as_no_row(sessions, engine):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    with engine.begin() as connection:
        connection.execute(
            text("update biomero_cluster_snapshot set payload_version = :v"),
            {"v": CLUSTER_SNAPSHOT_PAYLOAD_VERSION + 1})

    assert read_cluster_snapshot(sessions()) is None


def test_unreadable_payload_reads_as_no_row(sessions, engine):
    store_cluster_snapshot(sessions(), _snapshot(), now=NOW)
    with engine.begin() as connection:
        connection.execute(
            text("update biomero_cluster_snapshot set payload = 'not json'"))

    assert read_cluster_snapshot(sessions()) is None


# --- settings ----------------------------------------------------------------

def _config(slurm_values):
    import configparser
    configs = configparser.ConfigParser()
    configs.add_section("SLURM")
    for key, value in slurm_values.items():
        configs.set("SLURM", key, value)
    return configs


def _read_settings(configs):
    with patch.object(SlurmClient, "load_config", return_value=configs):
        return SlurmClient.read_cluster_check_settings()


def test_settings_defaults(monkeypatch):
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_TIMEOUT, raising=False)
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_INTERVAL, raising=False)

    settings = _read_settings(_config({}))

    assert settings.timeout == 10
    assert settings.interval == 60


def test_settings_from_ini(monkeypatch):
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_TIMEOUT, raising=False)
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_INTERVAL, raising=False)

    settings = _read_settings(_config(
        {"cluster_check_timeout": "20", "cluster_check_interval": "120"}))

    assert (settings.timeout, settings.interval) == (20, 120)


def test_settings_environment_overrides_ini(monkeypatch):
    monkeypatch.setenv(slurm_env.BIOMERO_CLUSTER_CHECK_TIMEOUT, "30")
    monkeypatch.setenv(slurm_env.BIOMERO_CLUSTER_CHECK_INTERVAL, "90")

    settings = _read_settings(_config(
        {"cluster_check_timeout": "20", "cluster_check_interval": "120"}))

    assert (settings.timeout, settings.interval) == (30, 90)


@pytest.mark.parametrize("timeout,expected", [
    ("0", 1), ("-5", 1), ("1", 1), ("300", 300), ("301", 300)])
def test_timeout_is_kept_in_range(monkeypatch, caplog, timeout, expected):
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_TIMEOUT, raising=False)

    with caplog.at_level(logging.WARNING):
        settings = _read_settings(_config({"cluster_check_timeout": timeout}))

    assert settings.timeout == expected
    if timeout != str(expected):
        assert "cluster_check_timeout" in caplog.text


@pytest.mark.parametrize("interval,expected", [
    ("0", 5), ("4", 5), ("5", 5), ("3600", 3600), ("3601", 3600)])
def test_interval_is_kept_in_range(monkeypatch, interval, expected):
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_INTERVAL, raising=False)

    settings = _read_settings(_config({"cluster_check_interval": interval}))

    assert settings.interval == expected


def test_a_value_that_is_not_a_number_falls_back_to_the_default(
        monkeypatch, caplog):
    monkeypatch.delenv(slurm_env.BIOMERO_CLUSTER_CHECK_TIMEOUT, raising=False)

    with caplog.at_level(logging.WARNING):
        settings = _read_settings(_config({"cluster_check_timeout": "soon"}))

    assert settings.timeout == 10
    assert "cluster_check_timeout" in caplog.text


# --- from_config -------------------------------------------------------------

@patch('biomero.slurm_client.Connection.create_session')
@patch('biomero.slurm_client.Connection.open')
@patch('biomero.slurm_client.Connection.put')
@patch('biomero.slurm_client.SlurmClient.run')
@patch('biomero.slurm_client.SlurmClient.__init__')
@patch('biomero.slurm_client.configparser.ConfigParser')
@pytest.mark.parametrize("resolve", [True, False])
def test_from_config_passes_resolve_workflow_images(
        mock_ConfigParser, mock_SlurmClient, _run, _put, _open, _session,
        slurm_configparser_factory, resolve):
    mock_SlurmClient.return_value = None
    mock_ConfigParser.return_value = slurm_configparser_factory(
        get_values={('ANALYTICS', 'sqlalchemy_url'): 'sqlite:///test.db',
                    ('SLURM', 'sacct_start_time'): None,
                    ('SLURM', 'sacct_days_ago'): None})

    SlurmClient.from_config(
        configfile='x.ini', init_slurm=False, config_only=True,
        resolve_workflow_images=resolve)

    assert mock_SlurmClient.call_args.kwargs[
        'resolve_workflow_images'] is resolve


def test_from_config_default_resolves_workflow_images():
    import inspect as inspect_module
    parameter = inspect_module.signature(
        SlurmClient.from_config).parameters['resolve_workflow_images']
    assert parameter.default is True


# --- Tracking database URL and the best-effort stale mark --------------------

def _analytics_config(url):
    import configparser
    configs = configparser.ConfigParser()
    configs.add_section("ANALYTICS")
    if url is not None:
        configs.set("ANALYTICS", "sqlalchemy_url", url)
    return configs


def _read_url(configs):
    with patch.object(SlurmClient, "load_config", return_value=configs):
        return SlurmClient.read_tracking_database_url()


def test_tracking_url_comes_from_the_ini(monkeypatch):
    monkeypatch.delenv(slurm_env.SQLALCHEMY_URL, raising=False)

    assert _read_url(_analytics_config("sqlite:///ini.db")) == \
        "sqlite:///ini.db"


def test_tracking_url_environment_wins_over_the_ini(monkeypatch):
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "sqlite:///env.db")

    assert _read_url(_analytics_config("sqlite:///ini.db")) == \
        "sqlite:///env.db"


def test_tracking_url_environment_works_without_the_section(monkeypatch):
    import configparser
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "sqlite:///env.db")

    assert _read_url(configparser.ConfigParser()) == "sqlite:///env.db"


def test_tracking_url_empty_environment_falls_back_to_the_ini(monkeypatch):
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "")

    assert _read_url(_analytics_config("sqlite:///ini.db")) == \
        "sqlite:///ini.db"


@pytest.mark.parametrize("ini_value", [None, ""])
def test_tracking_url_none_when_not_configured(monkeypatch, ini_value):
    monkeypatch.delenv(slurm_env.SQLALCHEMY_URL, raising=False)

    assert _read_url(_analytics_config(ini_value)) is None


def test_from_config_uses_the_same_url_precedence(monkeypatch):
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "sqlite:///env.db")
    configs = _analytics_config("sqlite:///ini.db")
    with patch.object(SlurmClient, "_tracking_database_url",
                      wraps=SlurmClient._tracking_database_url) as resolver, \
            patch.object(SlurmClient, "load_config", return_value=configs), \
            patch.object(SlurmClient, "__init__", return_value=None) as init:
        SlurmClient.from_config(
            init_slurm=False, config_only=True,
            resolve_workflow_images=False)

    resolver.assert_called_once_with(configs)
    assert init.call_args.kwargs["sqlalchemy_url"] == "sqlite:///env.db"


def test_mark_stale_marks_the_stored_check(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'mark.sqlite').as_posix()}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as session:
        store_cluster_snapshot(session, _snapshot(), now=NOW)
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, url)

    with patch.object(SlurmClient, "load_config",
                      return_value=_analytics_config(None)):
        assert SlurmClient.mark_cluster_check_stale("settings saved") is True

    with factory() as session:
        row = session.query(ClusterSnapshotCache).one()
        assert row.checked_at is None
    engine.dispose()


def test_mark_stale_without_a_database_url_logs_at_debug(
        monkeypatch, caplog):
    monkeypatch.delenv(slurm_env.SQLALCHEMY_URL, raising=False)

    with patch.object(SlurmClient, "load_config",
                      return_value=_analytics_config(None)), \
            patch("biomero.slurm_client.create_engine") as create, \
            caplog.at_level(logging.DEBUG, logger="biomero.slurm_client"):
        assert SlurmClient.mark_cluster_check_stale("x") is False

    create.assert_not_called()
    assert [r.levelno for r in caplog.records
            if "stale" in r.getMessage()] == [logging.DEBUG]


def test_mark_stale_never_raises_and_warns(monkeypatch, caplog):
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "sqlite:///x.db")

    with patch.object(SlurmClient, "load_config",
                      return_value=_analytics_config(None)), \
            patch("biomero.slurm_client.create_engine",
                  side_effect=RuntimeError("database down")), \
            caplog.at_level(logging.DEBUG, logger="biomero.slurm_client"):
        assert SlurmClient.mark_cluster_check_stale("x") is False

    assert [r.levelno for r in caplog.records
            if "stale" in r.getMessage()] == [logging.WARNING]


def test_mark_stale_never_raises_when_config_cannot_be_read():
    with patch.object(SlurmClient, "load_config",
                      side_effect=OSError("unreadable")):
        assert SlurmClient.mark_cluster_check_stale("x") is False


def test_mark_stale_disposes_its_engine_on_failure(monkeypatch):
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, "sqlite:///x.db")

    with patch.object(SlurmClient, "load_config",
                      return_value=_analytics_config(None)), \
            patch("biomero.slurm_client.create_engine") as create, \
            patch("biomero.slurm_client.mark_cluster_snapshot_stale",
                  side_effect=RuntimeError("boom")):
        assert SlurmClient.mark_cluster_check_stale("x") is False

    create.return_value.dispose.assert_called_once()


def test_mark_stale_leaves_an_open_clients_session_alone(
        tmp_path, monkeypatch):
    from biomero.database import EngineHolder, EngineManager
    url = f"sqlite:///{(tmp_path / 'held.sqlite').as_posix()}"
    monkeypatch.setenv(slurm_env.SQLALCHEMY_URL, url)
    monkeypatch.setenv("PERSISTENCE_MODULE", "eventsourcing_sqlalchemy")
    holder = EngineHolder()
    EngineManager.acquire(holder, sqlalchemy_url=url)
    try:
        engine_before = EngineManager._engine
        with patch.object(SlurmClient, "load_config",
                          return_value=_analytics_config(None)), \
                patch("biomero.slurm_client.EngineManager") as manager:
            SlurmClient.mark_cluster_check_stale("x")
        manager.release.assert_not_called()
        manager.get_session.assert_not_called()
        assert EngineManager._engine is engine_before
    finally:
        EngineManager.release(holder)
