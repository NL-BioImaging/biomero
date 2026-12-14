"""Unit tests for extracted SlurmClient config section parsers (#142)."""

import configparser

from biomero.constants import DEFAULT_SSH_RECOVERY_TIMEOUT
from biomero.slurm_client import SlurmClient

SHALLOWER_ENV_VARS = (
    "BIOMERO_REMOTE_SHALLOW_ZARR",
    "BIOMERO_REMOTE_SHALLOWER_WORKERS",
    "BIOMERO_REMOTE_SHALLOWER_PARTITION",
    "BIOMERO_REMOTE_SHALLOWER_MEM",
    "BIOMERO_REMOTE_SHALLOWER_TIME",
)


def test_parse_ssh_config_reads_ini(monkeypatch):
    cfg = configparser.ConfigParser()
    cfg.read_string(
        "[SSH]\n"
        "host = cluster.example.org\n"
        "inline_ssh_env = true\n"
        "[SLURM]\n"
        "ssh_recovery_timeout = 45\n"
    )
    monkeypatch.delenv("BIOMERO_SSH_RECOVERY_TIMEOUT", raising=False)
    parsed = SlurmClient._parse_ssh_config(cfg)
    assert parsed == {
        "host": "cluster.example.org",
        "ssh_recovery_timeout": 45,
        "inline_ssh_env": True,
    }


def test_parse_remote_shallower_config_reads_ini(monkeypatch):
    cfg = configparser.ConfigParser()
    cfg.read_string(
        "[SLURM]\n"
        "remote_shallow_zarr = true\n"
        "remote_shallower_workers = 4\n"
        "remote_shallower_partition = cpu\n"
        "remote_shallower_mem = 8G\n"
        "remote_shallower_time = 00:30:00\n"
    )
    for key in SHALLOWER_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    parsed = SlurmClient._parse_remote_shallower_config(cfg)
    assert parsed == {
        "remote_shallow_zarr": True,
        "remote_shallower_workers": 4,
        "remote_shallower_partition": "cpu",
        "remote_shallower_mem": "8G",
        "remote_shallower_time": "00:30:00",
    }


def test_parse_ssh_config_defaults(monkeypatch):
    monkeypatch.delenv("BIOMERO_SSH_RECOVERY_TIMEOUT", raising=False)
    parsed = SlurmClient._parse_ssh_config(configparser.ConfigParser())
    assert parsed == {
        "host": SlurmClient._DEFAULT_HOST,
        "ssh_recovery_timeout": DEFAULT_SSH_RECOVERY_TIMEOUT,
        "inline_ssh_env": SlurmClient._DEFAULT_INLINE_SSH_ENV,
    }


def test_parse_ssh_config_env_overrides_ini(monkeypatch):
    cfg = configparser.ConfigParser()
    cfg.read_string("[SLURM]\nssh_recovery_timeout = 45\n")
    monkeypatch.setenv("BIOMERO_SSH_RECOVERY_TIMEOUT", "120")
    assert SlurmClient._parse_ssh_config(cfg)["ssh_recovery_timeout"] == 120


def test_parse_remote_shallower_config_defaults(monkeypatch):
    for key in SHALLOWER_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    parsed = SlurmClient._parse_remote_shallower_config(
        configparser.ConfigParser())
    assert parsed == {
        "remote_shallow_zarr": False,
        "remote_shallower_workers": 1,
        "remote_shallower_partition": None,
        "remote_shallower_mem": None,
        "remote_shallower_time": None,
    }


def test_parse_remote_shallower_config_env_overrides_ini(monkeypatch):
    cfg = configparser.ConfigParser()
    cfg.read_string(
        "[SLURM]\n"
        "remote_shallower_workers = 4\n"
        "remote_shallower_partition = cpu\n"
    )
    for key in SHALLOWER_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BIOMERO_REMOTE_SHALLOWER_WORKERS", "8")
    monkeypatch.setenv("BIOMERO_REMOTE_SHALLOWER_PARTITION", "short")
    parsed = SlurmClient._parse_remote_shallower_config(cfg)
    assert parsed["remote_shallower_workers"] == 8
    assert parsed["remote_shallower_partition"] == "short"
