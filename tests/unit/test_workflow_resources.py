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
"""Configured resources per workflow: the sbatch flag list and its summary.

``get_workflow_job_params()`` was extracted from ``get_workflow_command()``;
the tables below pin the whole flag list so that the extraction changed
nothing. The expected values were recorded from the code before the extraction.
"""
import itertools
import re
from unittest.mock import patch

import pytest

from biomero.cluster_load import JobResources, resources_from_job_params
from biomero.constants import TRUTHY_VALUES
from biomero.slurm_client import SlurmClient

WORKFLOW_PARAMS = {
    "none": [], "part": [" --partition=wfpart"], "gres": [" --gres=gpu:wf:1"],
    "gpus": [" --gpus=wf:2"], "cpus": [" --cpus-per-task=4"],
}
GLOBAL = ["--partition=globpart", "--gres=gpu:glob:1"]


@pytest.fixture
def make_client(monkeypatch):
    monkeypatch.setenv("PERSISTENCE_MODULE", "eventsourcing_sqlalchemy")
    monkeypatch.setenv("SQLALCHEMY_URL", "sqlite:///:memory:")

    def make(inject_gpu_flag, workflow_params="none", gpu_partition=None,
             gpu_gres=None, gpu_gpus=None, default_partition=None,
             global_params=(), config_use_gpu=False, client=None):
        if client is None:
            with patch("biomero.slurm_client.Connection.create_session"), \
                    patch("biomero.slurm_client.Connection.open"), \
                    patch("biomero.slurm_client.Connection.put"), \
                    patch("biomero.slurm_client.SlurmClient.run"):
                client = SlurmClient("localhost", 8022, "slurm",
                                     remote_shallow_zarr=False,
                                     ssh_recovery_timeout=0)
        client.slurm_model_paths = {"wf": "p"}
        client.slurm_model_jobs = {"wf": "job.sh"}
        client.slurm_model_jobs_params = {
            "wf": list(WORKFLOW_PARAMS[workflow_params])}
        client.slurm_model_images = {"wf": "u/i"}
        client.slurm_model_use_gpu = {"wf": config_use_gpu}
        client.slurm_data_path = "/d"
        client.slurm_images_path = "/i"
        client.slurm_script_path = "/s"
        client.slurm_data_bind_path = None
        client.env_file_submission = False
        client.inject_gpu_flag = inject_gpu_flag
        client.gpu_partition = gpu_partition
        client.gpu_gres = gpu_gres
        client.gpu_gpus = gpu_gpus
        client.slurm_default_partition = default_partition
        client.slurm_global_job_params = list(global_params)
        return client
    return make


def submitted_flags(client: SlurmClient, use_gpu) -> tuple:
    """The sbatch flags and environment of a submitted run.

    Args:
        client (SlurmClient): The client built by ``make_client``.
        use_gpu: The run's CPU/GPU choice; None leaves it out.

    Returns:
        tuple: The ``--flag=value`` list and the sbatch environment.
    """
    kwargs = {} if use_gpu is None else {"use_gpu": use_gpu}
    cmd, env = client.get_workflow_command("wf", "1.0", "run1", **kwargs)
    return re.findall(r" (--[^ ]+)", cmd.split(" --output=")[0]), env


# (inject, use_gpu, workflow params, gpu_partition, gpu_gres, gpu_gpus,
#  default partition, global sbatch params, config_use_gpu) -> flags, GPU_FLAG
CASES = [
    ((True, None, "none", None, None, None, None, (), False), [], ""),
    ((True, None, "gpus", "gpupart", None, None, None, (), True),
     ["--gpus=wf:2", "--partition=gpupart"], "--nv"),
    ((True, True, "none", None, None, "a100:1", "defpart", (), False),
     ["--gpus=a100:1", "--partition=defpart"], "--nv"),
    ((True, True, "none", "gpupart", None, None, "defpart", GLOBAL, False),
     ["--partition=gpupart", "--gres=gpu:glob:1"], "--nv"),
    ((True, True, "none", "gpupart", "gpu:a100:1", None, None, (), False),
     ["--partition=gpupart", "--gres=gpu:a100:1"], "--nv"),
    ((True, True, "part", "gpupart", "gpu:a100:1", None, "defpart", (), False),
     ["--partition=wfpart", "--gres=gpu:a100:1"], "--nv"),
    ((True, True, "gres", "gpupart", "gpu:a100:1", "a100:1", None, (), False),
     ["--gres=gpu:wf:1", "--partition=gpupart", "--gpus=a100:1"], "--nv"),
    ((True, True, "cpus", "gpupart", "gpu:a100:1", None, "defpart", GLOBAL,
      False),
     ["--cpus-per-task=4", "--partition=gpupart", "--gres=gpu:a100:1"],
     "--nv"),
    ((True, False, "none", None, None, None, "defpart", GLOBAL, False),
     ["--partition=defpart", "--gres=gpu:glob:1"], ""),
    ((True, False, "none", "gpupart", "gpu:a100:1", None, "defpart", (), True),
     ["--partition=defpart"], ""),
    ((True, False, "gres", "gpupart", "gpu:a100:1", None, None, (), False),
     ["--gres=gpu:wf:1"], ""),
    ((False, None, "none", "gpupart", None, "a100:1", "defpart", (), True),
     ["--partition=gpupart", "--gpus=a100:1"], None),
    ((False, True, "none", "gpupart", "gpu:a100:1", None, None, (), False),
     [], None),
    ((False, True, "part", "gpupart", "gpu:a100:1", None, "defpart", (), True),
     ["--partition=wfpart", "--gres=gpu:a100:1"], None),
    ((False, False, "none", "gpupart", "gpu:a100:1", None, None, (), True),
     ["--partition=gpupart", "--gres=gpu:a100:1"], None),
    ((False, False, "gres", None, None, None, None, GLOBAL, False),
     ["--gres=gpu:wf:1", "--partition=globpart"], None),
]


@pytest.mark.parametrize("args,flags,gpu_flag", CASES)
def test_submission_flags_are_unchanged(make_client, args, flags, gpu_flag):
    """The whole flag list and GPU_FLAG equal what the old code produced."""
    inject, use_gpu, *config = args
    client = make_client(inject, *config)

    got, env = submitted_flags(client, use_gpu)

    assert got == flags
    assert env.get("GPU_FLAG") == gpu_flag
    assert client.get_workflow_job_params("wf", use_gpu) == flags


def legacy_wants_gpu(client: SlurmClient, use_gpu_value) -> bool:
    """Whether the old logic took the run as a GPU run."""
    if use_gpu_value is None:
        return client.slurm_model_use_gpu.get("wf", False)
    return str(use_gpu_value).lower() in TRUTHY_VALUES


def legacy_flags(client: SlurmClient, workflow: str, use_gpu_value) -> list:
    """Verbatim copy of the flag logic of get_workflow_command() before the
    extraction, as the reference for the grid below."""
    job_params = list(client.slurm_model_jobs_params[workflow])
    config_use_gpu = client.slurm_model_use_gpu.get(workflow, False)
    if use_gpu_value is None:
        use_gpu = config_use_gpu
    else:
        use_gpu = str(use_gpu_value).lower() in TRUTHY_VALUES
    if client.inject_gpu_flag and not use_gpu:
        pass
    elif client.inject_gpu_flag or config_use_gpu:
        if client.gpu_partition and not any(
                p.startswith(" --partition=") for p in job_params):
            job_params.append(f" --partition={client.gpu_partition}")
        if client.gpu_gres and not any(
                p.startswith(" --gres=") for p in job_params):
            job_params.append(f" --gres={client.gpu_gres}")
        if client.gpu_gpus and not any(
                p.startswith(" --gpus=") for p in job_params):
            job_params.append(f" --gpus={client.gpu_gpus}")
    return client.get_job_params(base_params=job_params)


def settings_grid():
    """Every combination of the settings, as a fresh iterator."""
    return itertools.product(
        [True, False], [None, True, False, "True", "no"], list(WORKFLOW_PARAMS),
        [None, "gpupart"], [None, "gpu:a100:1"], [None, "a100:1"],
        [None, "defpart"], [(), tuple(GLOBAL)], [False, True])


def test_submission_flags_match_the_old_logic_on_the_whole_grid(make_client):
    """Every combination of the settings gives the old flag list."""
    count = 0
    client = make_client(True)
    for inject, use_gpu, wf, gp, gg, gn, dflt, glob, cfg in settings_grid():
        make_client(inject, wf, gp, gg, gn, dflt, glob, cfg, client=client)
        expected = legacy_flags(client, "wf", use_gpu)
        got, env = submitted_flags(client, use_gpu)
        assert env.get("GPU_FLAG") == (
            ("--nv" if legacy_wants_gpu(client, use_gpu) else "")
            if inject else None)
        assert got == expected, (inject, use_gpu, wf, gp, gg, gn, dflt, glob)
        count += 1
    assert count == 2 * 5 * 5 * 2 * 2 * 2 * 2 * 2 * 2


@pytest.mark.parametrize("params,expected", [
    ([], JobResources(None, None, None, False)),
    (["--partition=cpu"], JobResources("cpu", None, None, False)),
    (["--partition=g", "--gres=gpu:a100:1"],
     JobResources("g", "gpu:a100:1", None, True)),
    (["--gres=gres/gpu:2,shard:1"],
     JobResources(None, "gres/gpu:2,shard:1", None, True)),
    (["--gres=mps:100"], JobResources(None, "mps:100", None, False)),
    (["--gres=gpu"], JobResources(None, "gpu", None, True)),
    (["--gpus-per-node=2"], JobResources(None, None, None, False)),
    (["--gpus=a100:1"], JobResources(None, None, "a100:1", True)),
])
def test_resources_from_job_params(params, expected):
    assert resources_from_job_params(params) == expected


def test_resources_for_cpu_and_gpu_run(make_client):
    client = make_client(True, "none", "gpupart", "gpu:a100:1",
                         default_partition="cpupart")

    cpu = client.get_workflow_resources("wf", False)
    gpu = client.get_workflow_resources("wf", True)

    assert cpu == JobResources("cpupart", None, None, False)
    assert gpu == JobResources("gpupart", "gpu:a100:1", None, True)


def test_workflow_gres_also_applies_to_cpu_runs(make_client):
    client = make_client(True, "gres", "gpupart", "gpu:a100:1")

    cpu = client.get_workflow_resources("wf", False)

    assert cpu.gres == "gpu:wf:1" and cpu.requests_gpu
    assert cpu == client.get_workflow_resources("wf", True)._replace(
        partition=None)


def test_run_choice_is_ignored_without_inject_gpu_flag(make_client):
    client = make_client(False, "none", "gpupart", "gpu:a100:1",
                         config_use_gpu=True)

    assert (client.get_workflow_resources("wf", False)
            == client.get_workflow_resources("wf", True))
    assert client.get_workflow_resources("wf", False).requests_gpu


def test_no_flag_leaves_the_partition_unset_and_global_flags_fill_in(
        make_client):
    client = make_client(True)

    assert client.get_workflow_resources("wf").partition is None
    assert make_client(True, global_params=GLOBAL
                       ).get_workflow_resources("wf") == JobResources(
        "globpart", "gpu:glob:1", None, True)


@pytest.mark.parametrize("inject,use_gpu,config_use_gpu,gpu_set,warns", [
    (True, True, False, False, True),
    (True, False, True, False, False),
    (True, True, False, True, False),
    (False, False, True, False, True),
    (False, True, False, False, False),
    (False, False, True, True, False),
])
def test_missing_gpu_defaults_warn_only_when_they_would_apply(
        make_client, caplog, inject, use_gpu, config_use_gpu, gpu_set, warns):
    client = make_client(inject, gpu_partition="gpupart" if gpu_set else None,
                         config_use_gpu=config_use_gpu)

    with caplog.at_level("WARNING", logger="biomero.slurm_client"):
        submitted_flags(client, use_gpu)

    assert any("requested GPU defaults" in r.message
               for r in caplog.records) is warns
