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
"""Slurm resources of a job, as plain values.

Pure helpers: no SSH connection and no database, so they also work for a
configuration-only client. Everything that needs the connection stays in
``SlurmClient``.
"""
from typing import List, NamedTuple, Optional

PARTITION_FLAG = "partition"
GRES_FLAG = "gres"
GPUS_FLAG = "gpus"
GRES_PREFIX = "gres/"
GPU_GRES_NAME = "gpu"


class JobResources(NamedTuple):
    """The resources one ``sbatch`` line asks for, as configured.

    Attributes:
        partition: Value of ``--partition``. None means the line has no
            such flag, so the scheduler's own default applies.
        gres: Value of ``--gres``, as configured (may be a list).
        gpus: Value of ``--gpus``.
        requests_gpu: True when ``gres`` names a ``gpu`` or ``gpus`` is set;
            other GPU flags (such as ``gpus-per-node``) are not looked at.
    """

    partition: Optional[str]
    gres: Optional[str]
    gpus: Optional[str]
    requests_gpu: bool


def flag_value(params: List[str], flag: str) -> Optional[str]:
    """Return the value of ``--flag=value`` in ``params``, if present.

    Args:
        params (List[str]): The sbatch flags of one job.
        flag (str): The flag name, without the leading dashes.

    Returns:
        Optional[str]: The flag's value, or None when the flag is absent.
    """
    prefix = f"--{flag}="
    return next(
        (param[len(prefix):] for param in params
         if param.startswith(prefix)), None)


def resources_from_job_params(params: List[str]) -> JobResources:
    """Derive the job resources from a list of ``--flag=value`` parameters.

    Args:
        params (List[str]): The sbatch flags of one job.

    Returns:
        JobResources: Partition, gres and gpus, and whether a GPU is asked.
    """
    partition = flag_value(params, PARTITION_FLAG)
    gres = flag_value(params, GRES_FLAG)
    gpus = flag_value(params, GPUS_FLAG)
    gres_names = [entry.strip().removeprefix(GRES_PREFIX).split(":")[0]
                  for entry in (gres or "").split(",")]
    return JobResources(partition, gres, gpus,
                        bool(gpus) or GPU_GRES_NAME in gres_names)
