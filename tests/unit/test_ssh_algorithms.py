import configparser
import logging
import socket

import paramiko
import pytest

from biomero.constants import DEFAULT_SSH_DISABLED_ALGORITHMS, slurm_env
from biomero.slurm_client import SlurmClient


def _config(text=""):
    configs = configparser.ConfigParser()
    configs.read_string(text)
    return configs


def test_default_disabled_algorithms_block_weak_fallbacks_in_paramiko():
    client = SlurmClient(config_only=True)
    disabled = client.connect_kwargs["disabled_algorithms"]

    expected = {
        category: list(algorithms)
        for category, algorithms in DEFAULT_SSH_DISABLED_ALGORITHMS.items()
    }
    assert disabled == expected

    # Verify against the pinned Paramiko Transport filter that no weak CBC
    # ciphers, 3DES, or SHA-1/MD5 MACs remain advertised while strong modern
    # algorithms stay available.
    sock_a, sock_b = socket.socketpair()
    try:
        transport = paramiko.Transport(sock_a, disabled_algorithms=disabled)
        ciphers = transport._filter_algorithm("ciphers")
        macs = transport._filter_algorithm("macs")
        kex = transport._filter_algorithm("kex")
        keys = transport._filter_algorithm("keys")
        pubkeys = transport._filter_algorithm("pubkeys")
    finally:
        sock_a.close()
        sock_b.close()

    assert not any(c.endswith("-cbc") for c in ciphers)
    assert "3des-cbc" not in ciphers
    assert any(c.endswith("-ctr") for c in ciphers)
    assert any("gcm" in c for c in ciphers)

    assert not any("sha1" in m or "md5" in m for m in macs)
    assert "hmac-sha2-256" in macs
    assert "hmac-sha2-512" in macs

    assert not any("sha1" in k for k in kex)
    assert "ssh-rsa" not in keys
    assert "ssh-dss" not in keys
    assert "ssh-rsa" not in pubkeys
    assert "ssh-ed25519" in keys


def test_disabled_algorithms_set_even_when_recovery_window_is_zero():
    client = SlurmClient(config_only=True, ssh_recovery_timeout=0)

    assert "disabled_algorithms" in client.connect_kwargs
    assert "3des-cbc" in client.connect_kwargs["disabled_algorithms"]["ciphers"]
    assert "hmac-md5" in client.connect_kwargs["disabled_algorithms"]["macs"]


def test_disabled_algorithms_does_not_mutate_shared_kwargs_or_defaults():
    shared = {"password": "secret"}
    client_a = SlurmClient(config_only=True, connect_kwargs=shared)
    client_b = SlurmClient(config_only=True)

    assert "disabled_algorithms" not in shared
    client_a.connect_kwargs["disabled_algorithms"]["ciphers"].append("custom")
    assert "custom" not in client_b.connect_kwargs["disabled_algorithms"]["ciphers"]
    assert "custom" not in DEFAULT_SSH_DISABLED_ALGORITHMS["ciphers"]


def test_caller_override_via_connect_kwargs_is_respected():
    allow_all = SlurmClient(
        config_only=True,
        connect_kwargs={"disabled_algorithms": {}},
    )
    assert allow_all.connect_kwargs["disabled_algorithms"] == {}

    custom = {"ciphers": ["3des-cbc"]}
    legacy = SlurmClient(
        config_only=True,
        connect_kwargs={"disabled_algorithms": custom},
    )
    assert legacy.connect_kwargs["disabled_algorithms"] == custom


def test_disabled_algorithms_are_logged(caplog):
    with caplog.at_level(logging.INFO, logger="biomero.slurm_client"):
        SlurmClient(config_only=True)
    assert any(
        "SSH disabled_algorithms:" in rec.message and "3des-cbc" in rec.message
        for rec in caplog.records
    )

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="biomero.slurm_client"):
        SlurmClient(config_only=True, connect_kwargs={"disabled_algorithms": {}})
    assert any(
        "SSH disabled_algorithms: none" in rec.message
        for rec in caplog.records
    )


def test_parse_ssh_config_disabled_algorithms_ini_and_env(monkeypatch):
    monkeypatch.delenv(slurm_env.BIOMERO_SSH_DISABLED_ALGORITHMS, raising=False)

    default_settings = SlurmClient._parse_ssh_config(_config())
    assert default_settings.disabled_algorithms is None

    ini_settings = SlurmClient._parse_ssh_config(_config(
        '[SSH]\n'
        'disabled_algorithms = {"ciphers": ["3des-cbc"]}\n'
    ))
    assert ini_settings.disabled_algorithms == {"ciphers": ["3des-cbc"]}

    monkeypatch.setenv(slurm_env.BIOMERO_SSH_DISABLED_ALGORITHMS, "{}")
    env_settings = SlurmClient._parse_ssh_config(_config(
        '[SSH]\n'
        'disabled_algorithms = {"ciphers": ["3des-cbc"]}\n'
    ))
    assert env_settings.disabled_algorithms == {}


@pytest.mark.parametrize("bad_value", [
    "not-json",
    '["3des-cbc"]',
    '{"ciphers": "3des-cbc"}',
    '{"": ["3des-cbc"]}',
    '{"ciphers": [""]}',
    '{"ciphers": [123]}',
])
def test_parse_disabled_algorithms_rejects_invalid_values(bad_value):
    with pytest.raises(ValueError, match="disabled_algorithms"):
        SlurmClient._parse_disabled_algorithms(bad_value)


def test_from_config_applies_disabled_algorithms_override(
        monkeypatch, tmp_path):
    ini = tmp_path / "slurm-config.ini"
    ini.write_text(
        "[SSH]\n"
        "host = cluster.example.org\n"
        'disabled_algorithms = {"ciphers": ["3des-cbc"]}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(slurm_env.BIOMERO_SLURM_CONFIG_FILE, str(ini))
    monkeypatch.delenv(slurm_env.BIOMERO_SSH_DISABLED_ALGORITHMS, raising=False)

    client = SlurmClient.from_config(config_only=True)
    assert client.connect_kwargs["disabled_algorithms"] == {
        "ciphers": ["3des-cbc"]
    }

    monkeypatch.setenv(slurm_env.BIOMERO_SSH_DISABLED_ALGORITHMS, "{}")
    legacy_client = SlurmClient.from_config(config_only=True)
    assert legacy_client.connect_kwargs["disabled_algorithms"] == {}


def test_invalid_disabled_algorithms_in_ini_warns_and_keeps_defaults(
        monkeypatch, caplog):
    monkeypatch.delenv(slurm_env.BIOMERO_SSH_DISABLED_ALGORITHMS, raising=False)
    with caplog.at_level(logging.WARNING, logger="biomero.slurm_client"):
        settings = SlurmClient._parse_ssh_config(_config(
            "[SSH]\ndisabled_algorithms = not-json\n"
        ))
    assert settings.disabled_algorithms is None
    assert any(
        "SSH.disabled_algorithms" in rec.message for rec in caplog.records
    )
