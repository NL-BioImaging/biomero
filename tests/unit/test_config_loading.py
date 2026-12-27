import configparser
import os

import pytest

from biomero.constants import DEFAULT_SSH_RECOVERY_TIMEOUT, slurm_env
from biomero.slurm_client import (
    RemoteShallowerSettings, SlurmClient, SshSettings,
)


def _write_config(path, workflow):
    path.write_text(
        "[WORKFLOWS]\n"
        f"{workflow}={workflow}\n"
        f"{workflow}_repo=https://example.test/{workflow}\n"
        f"{workflow}_job=jobs/{workflow}.sh\n",
        encoding="utf-8",
    )


def test_default_config_paths_remain_layered(monkeypatch):
    monkeypatch.delenv(slurm_env.BIOMERO_SLURM_CONFIG_FILE, raising=False)

    paths = SlurmClient.get_config_paths("extra.ini")

    assert paths == [
        os.path.expanduser(SlurmClient._DEFAULT_CONFIG_PATH_1),
        os.path.expanduser(SlurmClient._DEFAULT_CONFIG_PATH_2),
        os.path.expanduser(SlurmClient._DEFAULT_CONFIG_PATH_3),
        "extra.ini",
    ]


def test_authoritative_config_file_replaces_all_default_layers(
        monkeypatch, tmp_path):
    system_config = tmp_path / "system.ini"
    home_config = tmp_path / "home.ini"
    explicit_config = tmp_path / "explicit.ini"
    authoritative_config = tmp_path / "authoritative.ini"
    _write_config(system_config, "system")
    _write_config(home_config, "home")
    _write_config(explicit_config, "explicit")
    _write_config(authoritative_config, "authoritative")
    monkeypatch.setattr(SlurmClient, "_DEFAULT_CONFIG_PATH_1", str(system_config))
    monkeypatch.setattr(SlurmClient, "_DEFAULT_CONFIG_PATH_2", str(home_config))
    monkeypatch.setattr(SlurmClient, "_DEFAULT_CONFIG_PATH_3", str(home_config))
    monkeypatch.setenv(
        slurm_env.BIOMERO_SLURM_CONFIG_FILE,
        str(authoritative_config),
    )

    configs = SlurmClient.load_config(str(explicit_config))

    assert dict(configs.items("WORKFLOWS")) == {
        "authoritative": "authoritative",
        "authoritative_repo": "https://example.test/authoritative",
        "authoritative_job": "jobs/authoritative.sh",
    }
    assert SlurmClient.get_config_paths(str(explicit_config)) == [
        str(authoritative_config)
    ]
    assert SlurmClient.get_config_write_path() == str(authoritative_config)


def test_missing_authoritative_file_does_not_fall_back(monkeypatch, tmp_path):
    fallback_config = tmp_path / "fallback.ini"
    _write_config(fallback_config, "fallback")
    monkeypatch.setattr(SlurmClient, "_DEFAULT_CONFIG_PATH_1", str(fallback_config))
    monkeypatch.setenv(
        slurm_env.BIOMERO_SLURM_CONFIG_FILE,
        str(tmp_path / "missing.ini"),
    )

    configs = SlurmClient.load_config()

    assert isinstance(configs, configparser.ConfigParser)
    assert configs.sections() == []


# ------------------------------------------------------------------ #
# Section parsers used by from_config
# ------------------------------------------------------------------ #

SHALLOWER_ENV_VARS = (
    slurm_env.BIOMERO_REMOTE_SHALLOW_ZARR,
    slurm_env.BIOMERO_REMOTE_SHALLOWER_WORKERS,
    slurm_env.BIOMERO_REMOTE_SHALLOWER_PARTITION,
    slurm_env.BIOMERO_REMOTE_SHALLOWER_MEM,
    slurm_env.BIOMERO_REMOTE_SHALLOWER_TIME,
)

SHALLOWER_INI = (
    "[SLURM]\n"
    "remote_shallow_zarr = true\n"
    "remote_shallower_workers = 4\n"
    "remote_shallower_partition = cpu\n"
    "remote_shallower_mem = 8G\n"
    "remote_shallower_time = 00:30:00\n"
)


def _config(text=""):
    configs = configparser.ConfigParser()
    configs.read_string(text)
    return configs


@pytest.fixture
def no_parser_env(monkeypatch):
    for name in SHALLOWER_ENV_VARS + (slurm_env.BIOMERO_SSH_RECOVERY_TIMEOUT,):
        monkeypatch.delenv(name, raising=False)


def test_parse_ssh_config_reads_ini(no_parser_env):
    settings = SlurmClient._parse_ssh_config(_config(
        "[SSH]\n"
        "host = cluster.example.org\n"
        "inline_ssh_env = false\n"
        "[SLURM]\n"
        "ssh_recovery_timeout = 45\n"))

    assert settings == SshSettings(
        host="cluster.example.org",
        ssh_recovery_timeout=45,
        inline_ssh_env=False,
    )


def test_parse_ssh_config_defaults(no_parser_env):
    settings = SlurmClient._parse_ssh_config(_config())

    assert settings == SshSettings(
        host=SlurmClient._DEFAULT_HOST,
        ssh_recovery_timeout=DEFAULT_SSH_RECOVERY_TIMEOUT,
        inline_ssh_env=SlurmClient._DEFAULT_INLINE_SSH_ENV,
    )


def test_parse_ssh_config_env_overrides_ini(no_parser_env, monkeypatch):
    monkeypatch.setenv(slurm_env.BIOMERO_SSH_RECOVERY_TIMEOUT, "120")

    settings = SlurmClient._parse_ssh_config(
        _config("[SLURM]\nssh_recovery_timeout = 45\n"))

    assert settings.ssh_recovery_timeout == 120


def test_parse_remote_shallower_config_reads_ini(no_parser_env):
    settings = SlurmClient._parse_remote_shallower_config(
        _config(SHALLOWER_INI))

    assert settings == RemoteShallowerSettings(
        remote_shallow_zarr=True,
        remote_shallower_workers=4,
        remote_shallower_partition="cpu",
        remote_shallower_mem="8G",
        remote_shallower_time="00:30:00",
    )


def test_parse_remote_shallower_config_defaults(no_parser_env):
    settings = SlurmClient._parse_remote_shallower_config(_config())

    assert settings == RemoteShallowerSettings(
        remote_shallow_zarr=SlurmClient._DEFAULT_REMOTE_SHALLOW_ZARR,
        remote_shallower_workers=SlurmClient._DEFAULT_REMOTE_SHALLOWER_WORKERS,
        remote_shallower_partition=None,
        remote_shallower_mem=None,
        remote_shallower_time=None,
    )


@pytest.mark.parametrize("env_var, field, value, expected", [
    (slurm_env.BIOMERO_REMOTE_SHALLOW_ZARR, "remote_shallow_zarr",
     "false", False),
    (slurm_env.BIOMERO_REMOTE_SHALLOWER_WORKERS, "remote_shallower_workers",
     "8", 8),
    (slurm_env.BIOMERO_REMOTE_SHALLOWER_PARTITION,
     "remote_shallower_partition", "short", "short"),
    (slurm_env.BIOMERO_REMOTE_SHALLOWER_MEM, "remote_shallower_mem",
     "16G", "16G"),
    (slurm_env.BIOMERO_REMOTE_SHALLOWER_TIME, "remote_shallower_time",
     "01:00:00", "01:00:00"),
])
def test_parse_remote_shallower_config_env_overrides_ini(
        no_parser_env, monkeypatch, env_var, field, value, expected):
    monkeypatch.setenv(env_var, value)

    settings = SlurmClient._parse_remote_shallower_config(
        _config(SHALLOWER_INI))

    assert getattr(settings, field) == expected


@pytest.mark.parametrize("option", [
    "remote_shallower_partition",
    "remote_shallower_mem",
    "remote_shallower_time",
])
def test_parse_remote_shallower_config_empty_value_is_none(
        no_parser_env, option):
    settings = SlurmClient._parse_remote_shallower_config(
        _config(f"[SLURM]\n{option} =\n"))

    assert getattr(settings, option) is None


GPU_ENV_VARS = (
    slurm_env.BIOMERO_INJECT_GPU_FLAG,
    slurm_env.BIOMERO_GPU_PARTITION,
    slurm_env.GPU_PARTITION,
    slurm_env.BIOMERO_GPU_GRES,
    slurm_env.GPU_GRES,
    slurm_env.BIOMERO_GPU_GPUS,
    slurm_env.GPU_GPUS,
)

IMAGE_PULL_ENV_VARS = (
    slurm_env.BIOMERO_IMAGE_PULL_VIA_SBATCH,
    slurm_env.BIOMERO_PULL_CPUS,
    slurm_env.BIOMERO_PULL_MEM,
    slurm_env.BIOMERO_PULL_TIME,
    slurm_env.BIOMERO_PULL_CONCURRENCY,
    slurm_env.BIOMERO_PULL_PARTITION,
    slurm_env.BIOMERO_APPTAINER_TMPDIR,
    slurm_env.BIOMERO_APPTAINER_CACHEDIR,
)

GPU_INI = (
    "[SLURM]\n"
    "inject_gpu_flag = true\n"
    "gpu_partition = gpu\n"
    "gpu_gres = gpu:1\n"
    "gpu_gpus = a100:1\n"
)

IMAGE_PULL_INI = (
    "[SLURM]\n"
    "slurm_image_pull_via_sbatch = true\n"
    "image_pull_cpus = 4\n"
    "image_pull_mem = 16G\n"
    "image_pull_time = 01:00:00\n"
    "image_pull_concurrency = 3\n"
    "image_pull_partition = pull\n"
    "apptainer_tmpdir = /scratch/tmp\n"
    "apptainer_cachedir = /scratch/cache\n"
)


@pytest.fixture
def no_gpu_or_pull_env(monkeypatch):
    for name in GPU_ENV_VARS + IMAGE_PULL_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_parse_gpu_config_reads_ini(no_gpu_or_pull_env):
    from biomero.slurm_client import GpuSettings

    settings = SlurmClient._parse_gpu_config(_config(GPU_INI))

    assert settings == GpuSettings(
        inject_gpu_flag=True,
        gpu_partition="gpu",
        gpu_gres="gpu:1",
        gpu_gpus="a100:1",
    )


def test_parse_gpu_config_defaults(no_gpu_or_pull_env):
    from biomero.slurm_client import GpuSettings

    settings = SlurmClient._parse_gpu_config(_config())

    assert settings == GpuSettings(
        inject_gpu_flag=False,
        gpu_partition=None,
        gpu_gres=None,
        gpu_gpus=None,
    )


@pytest.mark.parametrize("env_var, field, value, expected", [
    (slurm_env.BIOMERO_INJECT_GPU_FLAG, "inject_gpu_flag", "false", False),
    (slurm_env.BIOMERO_GPU_PARTITION, "gpu_partition", "gpu-fast", "gpu-fast"),
    (slurm_env.GPU_PARTITION, "gpu_partition", "legacy-gpu", "legacy-gpu"),
    (slurm_env.BIOMERO_GPU_GRES, "gpu_gres", "gpu:2", "gpu:2"),
    (slurm_env.GPU_GRES, "gpu_gres", "gpu:v100:1", "gpu:v100:1"),
    (slurm_env.BIOMERO_GPU_GPUS, "gpu_gpus", "2", "2"),
    (slurm_env.GPU_GPUS, "gpu_gpus", "1", "1"),
])
def test_parse_gpu_config_env_overrides_ini(
        no_gpu_or_pull_env, monkeypatch, env_var, field, value, expected):
    monkeypatch.setenv(env_var, value)

    settings = SlurmClient._parse_gpu_config(_config(GPU_INI))

    assert getattr(settings, field) == expected


@pytest.mark.parametrize("option", [
    "gpu_partition",
    "gpu_gres",
    "gpu_gpus",
])
def test_parse_gpu_config_empty_value_is_none(no_gpu_or_pull_env, option):
    settings = SlurmClient._parse_gpu_config(_config(f"[SLURM]\n{option} =\n"))

    assert getattr(settings, option) is None


def test_parse_image_pull_config_reads_ini(no_gpu_or_pull_env):
    from biomero.slurm_client import ImagePullSettings

    settings = SlurmClient._parse_image_pull_config(_config(IMAGE_PULL_INI))

    assert settings == ImagePullSettings(
        slurm_image_pull_via_sbatch=True,
        image_pull_cpus="4",
        image_pull_mem="16G",
        image_pull_time="01:00:00",
        image_pull_concurrency=3,
        image_pull_partition="pull",
        apptainer_tmpdir="/scratch/tmp",
        apptainer_cachedir="/scratch/cache",
    )


def test_parse_image_pull_config_defaults(no_gpu_or_pull_env):
    from biomero.slurm_client import ImagePullSettings

    settings = SlurmClient._parse_image_pull_config(_config())

    assert settings == ImagePullSettings(
        slurm_image_pull_via_sbatch=False,
        image_pull_cpus=None,
        image_pull_mem=None,
        image_pull_time=None,
        image_pull_concurrency=1,
        image_pull_partition=None,
        apptainer_tmpdir=None,
        apptainer_cachedir=None,
    )


@pytest.mark.parametrize("env_var, field, value, expected", [
    (slurm_env.BIOMERO_IMAGE_PULL_VIA_SBATCH,
     "slurm_image_pull_via_sbatch", "false", False),
    (slurm_env.BIOMERO_PULL_CPUS, "image_pull_cpus", "8", "8"),
    (slurm_env.BIOMERO_PULL_MEM, "image_pull_mem", "32G", "32G"),
    (slurm_env.BIOMERO_PULL_TIME, "image_pull_time", "02:00:00", "02:00:00"),
    (slurm_env.BIOMERO_PULL_CONCURRENCY, "image_pull_concurrency", "5", 5),
    (slurm_env.BIOMERO_PULL_PARTITION, "image_pull_partition", "fast", "fast"),
    (slurm_env.BIOMERO_APPTAINER_TMPDIR,
     "apptainer_tmpdir", "/tmp/apptainer", "/tmp/apptainer"),
    (slurm_env.BIOMERO_APPTAINER_CACHEDIR,
     "apptainer_cachedir", "/cache/apptainer", "/cache/apptainer"),
])
def test_parse_image_pull_config_env_overrides_ini(
        no_gpu_or_pull_env, monkeypatch, env_var, field, value, expected):
    monkeypatch.setenv(env_var, value)

    settings = SlurmClient._parse_image_pull_config(_config(IMAGE_PULL_INI))

    assert getattr(settings, field) == expected


@pytest.mark.parametrize("option", [
    "image_pull_cpus",
    "image_pull_mem",
    "image_pull_time",
    "image_pull_partition",
    "apptainer_tmpdir",
    "apptainer_cachedir",
])
def test_parse_image_pull_config_empty_value_is_none(
        no_gpu_or_pull_env, option):
    settings = SlurmClient._parse_image_pull_config(
        _config(f"[SLURM]\n{option} =\n"))

    assert getattr(settings, option) is None
