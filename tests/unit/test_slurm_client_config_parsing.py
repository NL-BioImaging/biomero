"""Unit tests for extracted SlurmClient config section parsers (#142)."""

import configparser

from biomero.slurm_client import SlurmClient


def test_parse_ssh_config_reads_ini_and_env(monkeypatch):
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


def test_parse_remote_shallower_config_defaults_and_overrides(monkeypatch):
    cfg = configparser.ConfigParser()
    cfg.read_string(
        "[SLURM]\n"
        "remote_shallow_zarr = true\n"
        "remote_shallower_workers = 4\n"
        "remote_shallower_partition = cpu\n"
        "remote_shallower_mem = 8G\n"
        "remote_shallower_time = 00:30:00\n"
    )
    for key in (
        "BIOMERO_REMOTE_SHALLOW_ZARR",
        "BIOMERO_REMOTE_SHALLOWER_WORKERS",
        "BIOMERO_REMOTE_SHALLOWER_PARTITION",
        "BIOMERO_REMOTE_SHALLOWER_MEM",
        "BIOMERO_REMOTE_SHALLOWER_TIME",
    ):
        monkeypatch.delenv(key, raising=False)
    parsed = SlurmClient._parse_remote_shallower_config(cfg)
    assert parsed == {
        "remote_shallow_zarr": True,
        "remote_shallower_workers": 4,
        "remote_shallower_partition": "cpu",
        "remote_shallower_mem": "8G",
        "remote_shallower_time": "00:30:00",
    }
