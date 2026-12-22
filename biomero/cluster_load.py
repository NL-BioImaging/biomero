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
"""Slurm resources of a job and the cluster check result, as plain values.

Pure helpers: no SSH connection and no database, so they also work for a
configuration-only client. Everything that needs the connection stays in
``SlurmClient``; the stored row lives in ``database``.
"""
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional

PARTITION_FLAG = "partition"
GRES_FLAG = "gres"
GPUS_FLAG = "gpus"
GRES_PREFIX = "gres/"
GPU_GRES_NAME = "gpu"

# Why a cluster check failed. Never raw error text: the answer is shown to
# every member, the details go to the log.
FAILURE_UNREACHABLE = "unreachable"
FAILURE_AUTHENTICATION = "authentication"
FAILURE_OTHER = "other"
# Version of the stored snapshot payload; a reader skips other versions.
CLUSTER_SNAPSHOT_PAYLOAD_VERSION = 1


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


class ClusterSnapshot(NamedTuple):
    """The outcome of one cluster check.

    Attributes:
        reachable: True when the cluster answered and the installed
            versions could be read.
        failure: None when reachable, else ``FAILURE_UNREACHABLE`` (no
            connection in time), ``FAILURE_AUTHENTICATION`` or
            ``FAILURE_OTHER``.
        versions: The installed versions per configured workflow, newest
            first. Empty when the cluster was not reachable.
        checked_at: When the check ended (timezone-aware, UTC).
        stale: Set when a snapshot is read from the stored row: True when
            the row was marked stale or is older than the requested age. It
            is not part of the stored payload.
    """

    reachable: bool
    failure: Optional[str]
    versions: Dict[str, List[str]]
    checked_at: datetime
    stale: bool = False

    def to_payload(self) -> Dict[str, Any]:
        """Return the JSON-serialisable payload that is stored.

        Returns:
            Dict[str, Any]: Reachability, failure, versions and the time of
                the check as ISO 8601 text.
        """
        return {
            "reachable": self.reachable,
            "failure": self.failure,
            "versions": {name: list(tags)
                         for name, tags in self.versions.items()},
            "checked_at": self.checked_at.isoformat(),
        }

    @classmethod
    def from_payload(cls, payload: Dict[str, Any]) -> "ClusterSnapshot":
        """Build a snapshot from a stored payload.

        Args:
            payload (Dict[str, Any]): A payload of the current version.

        Returns:
            ClusterSnapshot: The snapshot (not stale).

        Raises:
            KeyError: If a field is missing.
            ValueError: If a field cannot be read.
        """
        return cls(
            reachable=bool(payload["reachable"]),
            failure=payload["failure"],
            versions={str(name): [str(tag) for tag in tags]
                      for name, tags in payload["versions"].items()},
            checked_at=datetime.fromisoformat(payload["checked_at"]))
