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
"""Unit tests for opt-in persistent Apptainer OCI layer cache (#44)."""
from unittest.mock import MagicMock

from biomero.constants import slurm_env
from biomero.slurm_client import SlurmClient
from .test_slurm_client import (  # noqa: F401
    set_env_vars,
    slurm_client,
    slurm_client_from_config_factory,
    slurm_configparser_factory,
)


def test_persistent_cache_env_constant_and_mapping():
    assert slurm_env.BIOMERO_APPTAINER_PERSISTENT_CACHE == (
        "BIOMERO_APPTAINER_PERSISTENT_CACHE"
    )
    assert ("SLURM", "apptainer_persistent_cache") in SlurmClient._CONFIG_ENV_VARS
    assert SlurmClient._CONFIG_ENV_VARS[("SLURM", "apptainer_persistent_cache")] == [
        slurm_env.BIOMERO_APPTAINER_PERSISTENT_CACHE
    ]


def test_persistent_cache_defaults_to_false(
    slurm_client_from_config_factory,  # noqa: F811
):
    client = slurm_client_from_config_factory()
    assert client.apptainer_persistent_cache is False


def test_persistent_cache_enabled_from_ini(
    slurm_client_from_config_factory,  # noqa: F811
):
    client = slurm_client_from_config_factory(
        config_values={"apptainer_persistent_cache": "true"}
    )
    assert client.apptainer_persistent_cache is True


def test_persistent_cache_env_overrides_ini(
    slurm_client_from_config_factory,  # noqa: F811
):
    client = slurm_client_from_config_factory(
        config_values={"apptainer_persistent_cache": "false"},
        env_values={slurm_env.BIOMERO_APPTAINER_PERSISTENT_CACHE: "true"},
    )
    assert client.apptainer_persistent_cache is True

    client_disabled = slurm_client_from_config_factory(
        config_values={"apptainer_persistent_cache": "true"},
        env_values={slurm_env.BIOMERO_APPTAINER_PERSISTENT_CACHE: "false"},
    )
    assert client_disabled.apptainer_persistent_cache is False


def test_sbatch_image_pull_propagates_persistent_cache_flag(
    slurm_client,  # noqa: F811
):
    slurm_client.apptainer_persistent_cache = False
    isolated_cmd = slurm_client._build_image_pull_sbatch_command(
        "pull_images.sh", "manifest.tsv", "status", 1
    )
    assert "BIOMERO_APPTAINER_PERSISTENT_CACHE=0" in isolated_cmd

    slurm_client.apptainer_persistent_cache = True
    persistent_cmd = slurm_client._build_image_pull_sbatch_command(
        "pull_images.sh", "manifest.tsv", "status", 1
    )
    assert "BIOMERO_APPTAINER_PERSISTENT_CACHE=1" in persistent_cmd


def test_direct_image_pull_propagates_persistent_cache_flag(
    slurm_client,  # noqa: F811
):
    slurm_client.run_commands = MagicMock(return_value=MagicMock(ok=True))

    slurm_client.apptainer_persistent_cache = False
    slurm_client._launch_direct_image_pulls(
        "pull_images.sh", "manifest.tsv", "status", 2, "sub1"
    )
    isolated_commands = slurm_client.run_commands.call_args.args[0]
    assert len(isolated_commands) == 2
    assert all(
        "BIOMERO_APPTAINER_PERSISTENT_CACHE=0" in cmd
        for cmd in isolated_commands
    )

    slurm_client.apptainer_persistent_cache = True
    slurm_client._launch_direct_image_pulls(
        "pull_images.sh", "manifest.tsv", "status", 2, "sub2"
    )
    persistent_commands = slurm_client.run_commands.call_args.args[0]
    assert len(persistent_commands) == 2
    assert all(
        "BIOMERO_APPTAINER_PERSISTENT_CACHE=1" in cmd
        for cmd in persistent_commands
    )
