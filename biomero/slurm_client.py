# -*- coding: utf-8 -*-
# Copyright 2023 Torec Luik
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
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple, Any
from uuid import UUID, uuid4
from fabric import Connection, Result
from fabric.transfer import Result as TransferResult
from invoke.exceptions import UnexpectedExit
from paramiko import SSHException
import configparser
import re
import requests_cache
from requests.adapters import HTTPAdapter
from urllib3.util import Retry
import importlib
import logging
import time as timesleep
from string import Template
from importlib_resources import files
import io
import os
import posixpath
import yaml
import shlex
import socket
import warnings
import hashlib
import json
import string
from biomero.constants import (
    slurm_env, queue_load, CLUSTER_STATUS_RETENTION_DAYS_DEFAULT, TRUTHY_VALUES, LOCK_FILE_PATTERN, COMMAND_NOT_FOUND_EXIT_CODE, DEFAULT_SLURM_LOCK_CMD,
    DEFAULT_SSH_RECOVERY_TIMEOUT, LOCK_WAIT_SECONDS, REMOTE_BUSY_EXIT_CODE, SSH_AUTH_TIMEOUT_SECONDS,
    SSH_BANNER_TIMEOUT_SECONDS, SSH_CONNECT_TIMEOUT_SECONDS,
    SSH_KEEPALIVE_SECONDS, SUBMISSION_JOB_NAME_PREFIX,
    SUBMISSION_REJECTED_EXIT_CODE, SUBMISSION_STATE_DIRECTORY,
    ARCHIVE_PARTIAL_SUFFIX, ARCHIVE_READY_SUFFIX, ARCHIVE_LOCK_SUFFIX,
    SCRIPT_UPDATE_LOCK_SUFFIX, TCP_KEEPALIVE_IDLE_SECONDS,
    TCP_KEEPALIVE_INTERVAL_SECONDS, TCP_KEEPALIVE_PROBES,
    TCP_USER_TIMEOUT_MILLISECONDS, TRANSFER_PARTIAL_SUFFIX,
    UNPACKED_MARKER_SUFFIX)
from biomero import ssh_recovery, remote_scripts
from biomero.eventsourcing import (
    WorkflowTracker, NoOpWorkflowTracker, Task, WorkflowRun)
from biomero.schema_parsers import DescriptorParserFactory
from biomero.views import JobAccounting, JobProgress, WorkflowAnalytics, WorkflowProgress
from biomero.database import (
    ClusterStatus, EngineManager, EngineHolder, JobProgressView, JobView, TaskExecution, WorkflowProgressView,
    cluster_status_is_due, read_cluster_status, store_cluster_status)
from eventsourcing.system import System, SingleThreadedRunner
from eventsourcing.persistence import IntegrityError as ESIntegrityError
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.sql import text
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# ``sbatch`` flags that ``build_sbatch_wrap_command`` sets itself, so that
# global ``sbatch_*`` settings must not add them.
SBATCH_WRAP_OWNED_FLAGS = frozenset({
    'job-name', 'output', 'error', 'export', 'wrap', 'parsable'})
# Flags that would break the single-process CPU helper job when set globally.
SHALLOWER_EXCLUDED_FLAGS = SBATCH_WRAP_OWNED_FLAGS | frozenset({
    'array', 'wait', 'quiet', 'ntasks', 'nodes', 'overcommit', 'gres',
    'gres-flags', 'cpus-per-gpu', 'mem-per-gpu'})
SHALLOWER_EXCLUDED_FLAG_PREFIXES = ('gpus', 'gpu-', 'ntasks-')

# Slurm job states after which a job does not change any more. sacct may add
# a suffix such as ``CANCELLED+`` or details such as ``CANCELLED by 1000``.
TERMINAL_JOB_STATES = frozenset({
    'COMPLETED', 'FAILED', 'CANCELLED', 'TIMEOUT', 'OUT_OF_MEMORY',
    'NODE_FAIL', 'BOOT_FAIL', 'DEADLINE', 'PREEMPTED', 'REVOKED'})
# Final states after which Slurm can requeue the job under the same job ID,
# while sacct may still report the ended attempt. Such a state is final only
# when squeue does not show the job queued or running again, also after
# waiting this many seconds once more.
REQUEUEABLE_JOB_STATES = frozenset({'NODE_FAIL', 'PREEMPTED'})
REQUEUE_RECHECK_SECONDS = 10
# ``check_job_status`` asks sacct up to this many times, waiting this many
# seconds in between, while it returns no rows (a freshly submitted job can take
# a while to show up on a busy cluster), then raises. 2.8.0 asked 3 times and
# waited 9 seconds in total.
DEFAULT_JOB_STATUS_ATTEMPTS = 5
DEFAULT_JOB_STATUS_RETRY_SECONDS = 3
# How long cached GitHub responses (workflow descriptors) stay fresh when the
# response carries no Cache-Control header of its own; with ``cache_control``
# on, a ``max-age`` sent by GitHub wins over these. Expired responses are
# revalidated by ETag, which costs no rate-limit quota, and with
# ``stale_if_error`` an expired one is served when GitHub fails (e.g. 429).
GITHUB_CACHE_VERSIONED_FALLBACK_SECONDS = 24 * 60 * 60
GITHUB_CACHE_UNVERSIONED_FALLBACK_SECONDS = 60 * 60
# Image inputs that ``unpack_data`` extracts from an input archive and then
# requires at the top level of the input folder. ``*.zarr`` also matches
# ``*.ome.zarr``.
ZARR_INPUT_PATTERNS = ("*.zarr", "*.ome.zarr")
TIFF_INPUT_PATTERNS = ("*.tiff", "*.tif")
DEFAULT_INPUT_FILTER = " ".join(ZARR_INPUT_PATTERNS + TIFF_INPUT_PATTERNS)
# Image pulls keep one status folder per submission below this folder of the
# Slurm script path, plus a ``latest`` pointer to the newest one.
IMAGE_PULL_STATUS_DIR = "image-pulls"
IMAGE_PULL_JOB_NAME = "biomero-pull-images"
# Status folders of older submissions are removed after this many days.
IMAGE_PULL_STATUS_RETENTION_DAYS = 7
# sbatch flags the image pull array sets itself; globals for them are ignored.
IMAGE_PULL_ARRAY_FLAGS = frozenset(
    {"array", "output", "error", "job-name", "export"})


class SshSettings(NamedTuple):
    """SSH connection and recovery settings read from the configuration.

    Attributes:
        host (str): The SSH host alias of the Slurm cluster.
        ssh_recovery_timeout (int): Window in seconds in which an interrupted
            SSH operation is retried.
        inline_ssh_env (bool): Whether environment variables are passed
            inline in remote commands.
    """

    host: str
    ssh_recovery_timeout: int
    inline_ssh_env: bool


class RemoteShallowerSettings(NamedTuple):
    """Remote shallower helper settings read from the configuration.

    Attributes:
        remote_shallow_zarr (bool): Whether results are shallowed on Slurm.
        remote_shallower_workers (int): Worker count of the helper job.
        remote_shallower_partition (Optional[str]): Partition of the helper
            job, or None for the default.
        remote_shallower_mem (Optional[str]): Memory of the helper job, or
            None for the default.
        remote_shallower_time (Optional[str]): Time limit of the helper job,
            or None for the default.
    """

    remote_shallow_zarr: bool
    remote_shallower_workers: int
    remote_shallower_partition: Optional[str]
    remote_shallower_mem: Optional[str]
    remote_shallower_time: Optional[str]


class PartitionLoad(NamedTuple):
    """How busy one Slurm partition is, as reported by sinfo and squeue.

    Nodes that run jobs on part of their CPUs count as allocated, not idle.

    Attributes:
        partition (str): The partition name.
        available (bool): Whether the partition accepts jobs (state ``up``).
        nodes_idle (int): Nodes without any running job.
        nodes_total (int): All nodes in the partition.
        cpus_idle (int): CPUs that no job uses.
        cpus_total (int): All CPUs in the partition.
        pending_jobs (int): Jobs of all users waiting for resources or
            priority in this partition; each task of a job array counts as
            one job. On a cluster that hides other users' jobs
            (``PrivateData``), only BIOMERO's own.
    """

    partition: str
    available: bool
    nodes_idle: int
    nodes_total: int
    cpus_idle: int
    cpus_total: int
    pending_jobs: int


class GresLoad(NamedTuple):
    """Free and total units of one generic resource (gres), such as GPUs.

    Attributes:
        gres (str): Name and type as in ``sbatch --gres``, for example
            ``gpu:a100``, or only the name when the cluster gives no type.
        free (int): Units no job uses, on nodes that accept jobs and have
            CPUs left (idle or mixed).
        total (int): All units on the nodes of the partition.
        requested (bool): Whether BIOMERO's GPU settings or workflow job
            parameters request this resource.
    """

    gres: str
    free: int
    total: int
    requested: bool


class QueueLoad(NamedTuple):
    """How busy the cluster is for BIOMERO's CPU and GPU jobs.

    Attributes:
        cpu (Optional[PartitionLoad]): The CPU partition, or None if unknown.
        gpu (Optional[PartitionLoad]): The GPU partition, or None when none is
            configured or it is unknown.
        gres (List[GresLoad]): Generic resources on the nodes where GPU jobs
            run, per type.
    """

    cpu: Optional[PartitionLoad]
    gpu: Optional[PartitionLoad]
    gres: List[GresLoad]

    def as_dict(self) -> Dict[str, Any]:
        """Return the load as plain JSON-ready values, keyed by
        ``constants.queue_load``."""
        return {
            queue_load.CPU: self.cpu._asdict() if self.cpu else None,
            queue_load.GPU: self.gpu._asdict() if self.gpu else None,
            queue_load.GRES: [entry._asdict() for entry in self.gres],
        }


class ClusterStatusSettings(NamedTuple):
    """Cluster status check settings read from the configuration.

    Attributes:
        interval_seconds (Optional[int]): Seconds between checks, or None when
            checks are off.
        retention_days (int): Days of check history to keep; 0 keeps none.
    """

    interval_seconds: Optional[int]
    retention_days: int


class SlurmJob:
    """Represents a job submitted to a Slurm cluster.

    This class encapsulates information and methods related to managing a job
    submitted to a Slurm cluster. It provides functionality to monitor the
    job's state, wait for completion, and perform cleanup operations.

    Attributes:
        job_id (int): The ID of the Slurm job.
        submit_result (Result): The result of submitting the job.
        ok (bool): Indicates whether the job submission was successful.
        job_state (str): The current state of the Slurm job.
        progress (str): The progress of the Slurm job.
        error_message (str): The error message, if any, encountered during job submission.
        wf_id (UUID): The workflow ID associated with the job.
        task_id (UUID): The task ID within the workflow.
        slurm_polling_interval (int): The polling interval (in seconds) for checking the job status.

    Example:
        # Submit some job with the SlurmClient
        submit_result, job_id, wf_id, task_id = slurmClient.run_workflow(
            workflow_name, workflow_version, input_data, email, time, wf_id,
            **kwargs)

        # Create a SlurmJob instance
        slurmJob = SlurmJob(submit_result, job_id, wf_id, task_id)

        if not slurmJob.ok:
            logger.warning(f"Error with job: {slurmJob.get_error()}")
        else:
            try:
                # heartbeat is a no-argument callback supplied by the caller.
                slurmJob.wait_for_completion(slurmClient, heartbeat=heartbeat)
                if not slurmJob.completed():
                    raise Exception(f"Job is not completed: {slurmJob}")
                else:
                    slurmJob.cleanup(slurmClient)
            except Exception as e:
                logger.error(f" ERROR WITH JOB: {e}")
                raise e

    """
    SLURM_POLLING_INTERVAL = 10  # seconds

    def __init__(self,
                 submit_result: Optional[Result],
                 job_id: int,
                 wf_id: UUID,
                 task_id: UUID,
                 slurm_polling_interval: int = SLURM_POLLING_INTERVAL,
                 log_file: str = None):
        """
        Initialize a SlurmJob instance.

        Args:
            submit_result (Optional[Result]): The result of submitting the
                job; None for a job this process did not submit (see
                ``from_job_id``), which is then not ``ok``.
            job_id (int): The Slurm job ID.
            wf_id (UUID): The workflow ID associated with this job.
            task_id (UUID): The task ID within the workflow.
            slurm_polling_interval (int, optional): The interval in seconds for 
                polling the job status. Defaults to SLURM_POLLING_INTERVAL.
            log_file (str, optional): The explicit Slurm output log file (or
                glob, e.g. ``omero-<jobid>_*.log`` for an array job) that this
                job was told to write to via ``sbatch --output``. Used to
                fetch/upload and clean up exactly the file(s) the job
                produced. Defaults to None, in which case the default
                ``omero-<jobid>.log`` workflow convention is used.
        """
        self.job_id = job_id
        self.wf_id = wf_id
        self.task_id = task_id
        self.slurm_polling_interval = slurm_polling_interval
        self.submit_result = submit_result
        self.log_file = log_file
        self.ok = self.submit_result is not None and self.submit_result.ok
        self.job_state = None
        self.progress = None
        self.error_message = getattr(self.submit_result, 'stderr', '')

    @classmethod
    def from_job_id(cls, job_id, wf_id=None, task_id=None, **kwargs):
        """Monitor an already submitted job without submitting it again.

        This process did not verify the submission, so the job is not ``ok``:
        monitoring it with ``wait_for_completion`` is the way to find out.
        Submission reconciliation remains the caller's responsibility.
        """
        return cls(None, int(job_id), wf_id, task_id, **kwargs)

    @staticmethod
    def state_name(state: Optional[str]) -> str:
        """Return the bare Slurm state from a raw sacct/squeue state.

        sacct may add a suffix (``CANCELLED+``) or details
        (``CANCELLED by 1000``).

        Args:
            state (Optional[str]): The raw state, or None.

        Returns:
            str: The state name, for example ``CANCELLED``; empty if unknown.
        """
        parts = (state or '').split()
        return parts[0].rstrip('+') if parts else ''

    @staticmethod
    def is_terminal(state: Optional[str]) -> bool:
        """Tell whether a (raw) job state is final."""
        return SlurmJob.state_name(state) in TERMINAL_JOB_STATES

    @staticmethod
    def ended_without_success(state: Optional[str]) -> bool:
        """Tell whether a (raw) job state is final and not COMPLETED.

        Failed, cancelled, timed-out, out-of-memory ... jobs are never
        re-attached to on resume; a COMPLETED job may be, so that its
        outputs are processed instead of running the analysis again.
        """
        return (SlurmJob.is_terminal(state)
                and SlurmJob.state_name(state) != 'COMPLETED')

    def wait_for_completion(self, slurmClient, omeroConn=None, *,
                            heartbeat=None, track_progress=True,
                            update_task=True, strict_status=False) -> str:
        """
        Wait for the Slurm job to reach completion, cancellation, failure, or timeout.

        Args:
            slurmClient: The Slurm client.
            omeroConn: Deprecated, kept for callers of BIOMERO 2.8.0 that pass
                the connection positionally. Its ``keepAlive()`` is used as the
                heartbeat; pass ``heartbeat`` instead. Will be removed in a
                future major release.
            heartbeat: Optional no-argument callback, invoked before each poll.
                Return values are ignored; raise to abort monitoring. Exceptions
                propagate unchanged without marking the Slurm job failed.
                Takes precedence over ``omeroConn``.
            track_progress: Read analysis progress from job logs (default True).
            update_task: Publish task status/progress (default True). Helpers
                whose success also requires report validation can disable this.
            strict_status: Raise on unavailable status instead of recording a
                failure. This lets resumable callers preserve an existing job.

        Returns:
            str: The final state of the Slurm job.
        """
        heartbeat = self._resolve_heartbeat(omeroConn, heartbeat)
        with ssh_recovery.scope(slurmClient, heartbeat) as recovery:
            while not self.is_terminal(self.job_state):
                recovery.pulse()
                self._poll_state(slurmClient, strict_status)
                self._publish_progress(
                    slurmClient, track_progress, update_task)
                if not self.is_terminal(self.job_state):
                    timesleep.sleep(self.slurm_polling_interval)
        self._log_finished(track_progress)
        return self.job_state

    @staticmethod
    def _resolve_heartbeat(omeroConn, heartbeat):
        """Return the heartbeat to use, adapting the deprecated connection.

        Raises:
            TypeError: If the heartbeat is not callable.
        """
        if omeroConn is not None:
            warnings.warn(
                "wait_for_completion(slurmClient, omeroConn) is deprecated; "
                "pass heartbeat=omeroConn.keepAlive instead",
                DeprecationWarning, stacklevel=3)
            if heartbeat is None:
                heartbeat = omeroConn.keepAlive
        if heartbeat is not None and not callable(heartbeat):
            raise TypeError('heartbeat must be callable')
        return heartbeat

    def _poll_state(self, slurmClient, strict_status: bool):
        """Ask Slurm for the job state and record it as ``job_state``.

        Raises:
            RuntimeError: If ``strict_status`` and the state is unavailable.
        """
        job_status_dict, poll_result = slurmClient.check_job_status(
            [self.job_id])
        state = job_status_dict.get(self.job_id, 'UNKNOWN')
        status_unavailable = (poll_result is None or not poll_result.ok)
        if strict_status and (status_unavailable or state == 'UNKNOWN'):
            raise RuntimeError(
                f'Slurm job {self.job_id} state unavailable; '
                'retry monitoring to adopt the existing job')
        if status_unavailable:
            self.job_state = "FAILED"
            self.error_message = getattr(poll_result, 'stderr', '')
            logger.warning(f'Error checking job status: {self.error_message}')
        else:
            self.job_state = self._follow_requeue(slurmClient, state)

    def _follow_requeue(self, slurmClient, state: str) -> str:
        """Return the requeued job's state if Slurm requeued it, else state.

        Only a state in ``REQUEUEABLE_JOB_STATES`` is checked: the job keeps
        its ID when requeued, so monitoring (and cancelling) continue on it.
        """
        ended_state = self.state_name(state)
        if ended_state not in REQUEUEABLE_JOB_STATES:
            return state
        requeued_state = slurmClient.find_requeued_job_state(self.job_id)
        if requeued_state is None:
            logger.info(f"Slurm job {self.job_id} ended in {ended_state} and "
                        "was not requeued")
            return state
        logger.info(f"Slurm job {self.job_id} was requeued after "
                    f"{ended_state}; still waiting (now {requeued_state})")
        return requeued_state

    def _publish_progress(self, slurmClient, track_progress: bool,
                          update_task: bool):
        """Read the analysis progress and publish state and progress."""
        if track_progress:
            self.progress = slurmClient.get_active_job_progress(self.job_id)
        if update_task:
            slurmClient.workflowTracker.update_task_status(
                self.task_id, self.job_state)
            if track_progress:
                slurmClient.workflowTracker.update_task_progress(
                    self.task_id, self.progress)

    def _log_finished(self, track_progress: bool):
        """Log how the job ended and where to find its log."""
        logger.info(f"Job {self.job_id} finished: {self.job_state}")
        if self.log_file:
            logger.info(f'Slurm output: {self.log_file}')
        elif track_progress:
            logger.info(
                f"You can get the logfile using `Slurm Get Update` on job {self.job_id}")

    def cleanup(self, slurmClient) -> Result:
        """
        Cleanup remaining log files.

        Args:
            slurmClient: The Slurm client.

        Returns:
            Result: The result of the cleanup operation.
        """
        return slurmClient.cleanup_tmp_files(self.job_id,
                                             logfile=self.log_file)

    def completed(self):
        """
        Check if the Slurm job has completed successfully.

        Returns:
            bool: True if the job has completed; False otherwise.
        """
        return self.job_state == "COMPLETED" or self.job_state == "COMPLETED+"

    def get_error(self) -> str:
        """
        Get the error message associated with the Slurm job submission.

        Returns:
            str: The error message, or an empty string if no error occurred.
        """
        return self.error_message

    def __str__(self):
        """
        Return a string representation of the SlurmJob instance.

        Returns:
            str: String representation.
        """
        properties = ', '.join(
            f"{key}={value}" for key, value in self.__dict__.items())
        return f"SlurmJob({properties})"


class SlurmClient(Connection):
    """A client for connecting to and interacting with a Slurm cluster over
    SSH.

    This class extends the Connection class, adding methods and
    attributes specific to working with Slurm.

    SlurmClient accepts the same arguments as Connection. Below only
    mentions the added ones:

    The easiest way to set this client up is by using a slurm-config.ini
    and the from_config() method.

    Attributes:
        slurm_data_path (str): The path to the directory containing the
            data files for Slurm jobs.
        slurm_images_path (str): The path to the directory containing
            the Singularity images for Slurm jobs.
        slurm_converters_path (str): The path to the directory containing
            the Singularity images for file converters.
        slurm_model_paths (dict): A dictionary containing the paths to
            the Singularity images for specific Slurm job models.
        slurm_model_repos (dict): A dictionary containing the git
            repositories of Singularity images for specific Slurm job models.
        slurm_model_images (dict): A dictionary containing the dockerhub
            of the Singularity images for specific Slurm job models.
            Will fill automatically from the data in the git repository,
            if you set init_slurm.
        slurm_script_path (str): The path to the directory containing
            the Slurm job submission scripts on Slurm.
        slurm_script_repo (str): The git https URL for cloning the repo
            containing the Slurm job submission scripts. Optional.

    Example:

        # Create a SlurmClient object as contextmanager

        with SlurmClient.from_config() as client:

            # Run a command on the remote host

            result = client.run('sbatch myjob.sh')

            # Check whether the command succeeded

            if result.ok:
                print('Job submitted successfully!')

            # Print the output of the command

            print(result.stdout)

    Example 2:

        # Create a SlurmClient and setup Slurm (download containers etc.)

        with SlurmClient.from_config(init_slurm=True) as client:

            client.run_workflow(...)

    """
    _DEFAULT_CONFIG_PATH_1 = "/etc/slurm-config.ini"
    _DEFAULT_CONFIG_PATH_2 = "/OMERO/slurm-config.ini"
    _DEFAULT_CONFIG_PATH_3 = "~/slurm-config.ini"
    _DEFAULT_HOST = "slurm"
    _DEFAULT_INLINE_SSH_ENV = True
    _DEFAULT_REMOTE_SHALLOW_ZARR = False
    _DEFAULT_REMOTE_SHALLOWER_WORKERS = 1
    _DEFAULT_SLURM_DATA_PATH = "my-scratch/data"
    _DEFAULT_SLURM_IMAGES_PATH = "my-scratch/singularity_images/workflows"
    _DEFAULT_SLURM_CONVERTERS_PATH = "my-scratch/singularity_images/converters"
    _DEFAULT_SLURM_GIT_SCRIPT_PATH = "slurm-scripts"
    _DEFAULT_SACCT_START_TIME = "2023-01-01"
    _DEFAULT_SLURM_ZIP_CMD = "$(command -v 7z || command -v 7za)"
    _DEFAULT_SLURM_LOCK_CMD = DEFAULT_SLURM_LOCK_CMD
    _CONFIG_ENV_VARS = {
        ("ANALYTICS", "sqlalchemy_url"): [slurm_env.SQLALCHEMY_URL],
        ("SLURM", "slurm_default_partition"): [
            slurm_env.BIOMERO_DEFAULT_PARTITION],
        ("SLURM", "sacct_start_time"): [
            slurm_env.BIOMERO_SACCT_START_TIME],
        ("SLURM", "sacct_days_ago"): [
            slurm_env.BIOMERO_SACCT_START_DAYS_AGO],
        ("ANALYTICS", "analytics_rebuild_start_time"): [
            slurm_env.BIOMERO_ANALYTICS_REBUILD_START_TIME],
        ("ANALYTICS", "analytics_rebuild_days_ago"): [
            slurm_env.BIOMERO_ANALYTICS_REBUILD_DAYS_AGO],
        ("SLURM", "env_file_submission"): [
            slurm_env.BIOMERO_ENV_FILE_SUBMISSION],
        ("SLURM", "inject_gpu_flag"): [
            slurm_env.BIOMERO_INJECT_GPU_FLAG],
        ("SLURM", "gpu_partition"): [
            slurm_env.BIOMERO_GPU_PARTITION, slurm_env.GPU_PARTITION],
        ("SLURM", "gpu_gres"): [
            slurm_env.BIOMERO_GPU_GRES, slurm_env.GPU_GRES],
        ("SLURM", "gpu_gpus"): [
            slurm_env.BIOMERO_GPU_GPUS, slurm_env.GPU_GPUS],
        ("SLURM", "slurm_image_pull_via_sbatch"): [
            slurm_env.BIOMERO_IMAGE_PULL_VIA_SBATCH],
        ("SLURM", "image_pull_cpus"): [slurm_env.BIOMERO_PULL_CPUS],
        ("SLURM", "image_pull_mem"): [slurm_env.BIOMERO_PULL_MEM],
        ("SLURM", "image_pull_time"): [slurm_env.BIOMERO_PULL_TIME],
        ("SLURM", "image_pull_concurrency"): [
            slurm_env.BIOMERO_PULL_CONCURRENCY],
        ("SLURM", "image_pull_partition"): [
            slurm_env.BIOMERO_PULL_PARTITION],
        ("SLURM", "apptainer_tmpdir"): [
            slurm_env.BIOMERO_APPTAINER_TMPDIR],
        ("SLURM", "apptainer_cachedir"): [
            slurm_env.BIOMERO_APPTAINER_CACHEDIR],
        ("SLURM", "slurm_zip_cmd"): [slurm_env.BIOMERO_SLURM_ZIP_CMD],
        ("SLURM", "slurm_lock_cmd"): [slurm_env.BIOMERO_SLURM_LOCK_CMD],
        ("SLURM", "ssh_recovery_timeout"): [
            slurm_env.BIOMERO_SSH_RECOVERY_TIMEOUT],
        ("SLURM", "remote_shallow_zarr"): [
            slurm_env.BIOMERO_REMOTE_SHALLOW_ZARR],
        ("SLURM", "remote_shallower_workers"): [
            slurm_env.BIOMERO_REMOTE_SHALLOWER_WORKERS],
        ("SLURM", "remote_shallower_partition"): [
            slurm_env.BIOMERO_REMOTE_SHALLOWER_PARTITION],
        ("SLURM", "remote_shallower_mem"): [
            slurm_env.BIOMERO_REMOTE_SHALLOWER_MEM],
        ("SLURM", "remote_shallower_time"): [
            slurm_env.BIOMERO_REMOTE_SHALLOWER_TIME],
        ("SLURM", "cluster_status_interval"): [
            slurm_env.BIOMERO_CLUSTER_STATUS_INTERVAL],
        ("SLURM", "cluster_status_retention_days"): [
            slurm_env.BIOMERO_CLUSTER_STATUS_RETENTION_DAYS],
    }
    _OUT_SEP = "--split--"
    _VERSION_CMD = "ls -h \"{slurm_images_path}/{image_path}\" | grep -oP '(?<=\\-|\\_)(v.+|latest)(?=.simg|.sif)'"
    _CONVERTER_VERSION_CMD = "ls -h \"{converter_path}\" | grep -oP '(convert_.+)(?=.simg|.sif)' | awk '{{n=split($0, a, \"_\"); last=a[n]; sub(\"_\"last\"$\", \"\", $0); print $0, last}}'"
    # Note, grep returns exitcode 1 if no match is found!
    # This will translate into a UnexpectedExit error, so mute that if you
    # don't care about empty.
    # Like below with the "|| :".
    # Data could legit be empty.
    _DATA_CMD = "ls -h \"{slurm_data_path}\" | grep -oP '.+(?=.zip)' || :"
    _ALL_JOBS_CMD = "sacct --starttime {start_time} --endtime {end_time} --state {states} -o {columns} -n -X "
    _ACTIVE_JOBS_CMD = "squeue -u $USER --nohead --format %F"
    # One line per partition: name (``*`` marks the scheduler default),
    # availability, nodes and CPUs as allocated/idle/other/total.
    _PARTITION_LOAD_CMD = 'sinfo --noheader --format="%P|%a|%F|%C"'
    # One line per node and partition with generic resources (GPUs): node,
    # partition, configured and used gres, state. Wide fields so nothing is
    # cut off; tr squeezes the padding and grep drops the nodes whose gres
    # field (the third) is "(null)" (its "|| :" keeps a cluster without any
    # from failing the call).
    _SLURM_NULL = "(null)"
    _NODE_GRES_CMD = (
        'sinfo --noheader --Node --Format="NodeHost:200|,Partition:200|,'
        'Gres:500|,GresUsed:500|,StateCompact:50|"'
        f' | tr -s " " | grep -v "^[^|]*|[^|]*|{_SLURM_NULL}" || :')
    # Pending jobs of all users counted per partition list and reason
    # (``<count> <partitions>|<reason>``); --array lists each task of a job
    # array. The done mark shows squeue completed, as the pipeline's exit
    # status is that of uniq.
    _SQUEUE_DONE_MARK = "squeue-done"
    _PENDING_JOBS_CMD = (
        '{ squeue --noheader --array --states=PENDING --format="%P|%r"'
        f' && echo {_SQUEUE_DONE_MARK}; }} | sort | uniq -c')
    # Pending reasons of jobs that wait in the queue for others (a jam);
    # jobs that are held or wait for a dependency or a begin time do not.
    _WAITING_REASONS = ("Resources", "Priority")
    _DEFAULT_PARTITION_MARK = "*"
    _PARTITION_UP = "up"
    # Node states that leave CPUs for a new job; flags such as "~" (powered
    # down) and "*" (not responding) follow the state.
    _NODE_STATES_WITH_ROOM = ("idle", "mix")
    _NODE_STATE_FLAGS = "*~#!%$@^-+"
    # One gres entry: name, optional type and unit count (``gpu:a100:4``).
    _GRES_ENTRY = re.compile(
        r"^(?P<name>[^:]+)(?::(?P<type>[^:]+))?:(?P<count>\d+)$")
    # The gres name of ``--gpus`` requests.
    _GPU_GRES_NAME = "gpu"
    _ECHO_CMD = 'echo " "'
    _JOB_STATUS_CMD = "sacct -n -o JobId,State,End -X -j {slurm_job_id}"
    # The job's current state at the controller; empty or an error once the
    # job left the queue.
    _QUEUE_STATE_CMD = "squeue -h -j {slurm_job_id} -o %T"
    # squeue's error for a job ID the controller no longer knows.
    _UNKNOWN_JOB_ERROR = "Invalid job id specified"
    # --user restricts the cancel to jobs of the account running it, expanded
    # on the remote side like the other commands' $USER.
    _CANCEL_JOBS_CMD = 'scancel --user="$USER" {slurm_job_ids}'
    # TODO move all commands to a similar format.
    # Then maybe allow overwrite from slurm-config.ini
    _LOGFILE = "omero-{slurm_job_id}.log"
    _CONVERTER_LOGFILE = "\"omero-{slurm_job_id}\"_*.log"
    _TAIL_LOG_CMD = "tail -n {n} \"{log_file}\" | strings"
    # A requeued job appends to the same log, so keep only the last match
    _LOGFILE_DATA_CMD = "cat \"{log_file}\" | perl -wne '/Running [\\w-]+? Job w\\/ .+? \\| .+? \\| (.+?) \\|.*/i and $d=$1; END{{print $d if defined $d}}'"
    _FOLDER_INPUT_TYPES = ('image', 'file', 'array',
                           'measurement', 'executable')
    # Folder-type inputs that the user can supply as OMERO file-annotation IDs
    # (i.e. not images — those are handled by Image_Transfer).
    _FILE_ATTACHMENT_TYPES = ('file', 'array', 'measurement', 'executable')

    @classmethod
    def get_authoritative_config_path(cls):
        """Return the configured authoritative ini path, if enabled."""
        config_path = os.getenv(slurm_env.BIOMERO_SLURM_CONFIG_FILE)
        if not config_path or not config_path.strip():
            return None
        return os.path.expanduser(config_path.strip())

    @classmethod
    def get_config_paths(cls, configfile: str = '') -> list[str]:
        """Resolve config paths in effective read order.

        ``BIOMERO_SLURM_CONFIG_FILE`` enables authoritative-file mode and
        replaces all default and caller-supplied config layers.
        """
        authoritative_path = cls.get_authoritative_config_path()
        if authoritative_path:
            return [authoritative_path]
        return [
            os.path.expanduser(cls._DEFAULT_CONFIG_PATH_1),
            os.path.expanduser(cls._DEFAULT_CONFIG_PATH_2),
            os.path.expanduser(cls._DEFAULT_CONFIG_PATH_3),
            os.path.expanduser(configfile),
        ]

    @classmethod
    def get_config_write_path(cls) -> str:
        """Resolve the writable admin overlay or authoritative ini path.

        Used by the OMERO.biomero admin UI to know which file to save its
        settings to.
        """
        return (cls.get_authoritative_config_path()
                or os.path.expanduser(cls._DEFAULT_CONFIG_PATH_3))

    # The file sets whose reading was already logged at INFO.
    _logged_config_sources = set()

    @classmethod
    def load_config(cls, configfile: str = '') -> configparser.ConfigParser:
        """Load BIOMERO configuration using the effective path policy.

        Logs which files were read, and warns when authoritative-file mode
        ignores a caller-supplied ``configfile`` or its file is missing.
        """
        configs = configparser.ConfigParser(allow_no_value=True)
        paths_read = configs.read(cls.get_config_paths(configfile))
        # Every client creation loads the configuration: log the files at INFO
        # the first time only.
        sources = tuple(paths_read)
        level = (logging.DEBUG if sources in cls._logged_config_sources
                 else logging.INFO)
        cls._logged_config_sources.add(sources)
        logger.log(level, f"Read BIOMERO configuration from "
                          f"{', '.join(paths_read) or 'no file'}")
        authoritative_path = cls.get_authoritative_config_path()
        if authoritative_path:
            if configfile:
                logger.warning(
                    f"Ignoring config file {configfile}: "
                    f"{slurm_env.BIOMERO_SLURM_CONFIG_FILE} makes "
                    f"{authoritative_path} the only configuration file")
            if authoritative_path not in paths_read:
                logger.warning(
                    f"Authoritative config file {authoritative_path} "
                    f"({slurm_env.BIOMERO_SLURM_CONFIG_FILE}) was not found "
                    f"or not readable; using defaults and environment "
                    f"variables")
        return configs

    @staticmethod
    def _get_config_value(configs,
                          section: str,
                          option: str,
                          default,
                          env_vars: list[str] = None,
                          value_type=str,
                          empty_is_none: bool = False):
        """
        Helper method to get a configuration value with support for type conversion,
        environment variable override, and default value handling.

        Args:
            configs: The ConfigParser object containing the configurations.
            section: The section in the config file to look for the option.
            option: The option name in the config file. 
            default: The default value to use if the option is not found in the config file.
            env_vars: A list of environment variable names to check for an override. The first one found will be used. Defaults to None (no environment variable override).
            value_type: The expected type of the configuration value (e.g., str, int, bool). Defaults to str.
            empty_is_none: If True, treats empty string values as None. Defaults to False.
        Returns:
            The configuration value, potentially overridden by an environment variable and converted to the specified type.

        """

        if value_type is bool:
            try:
                value = configs.getboolean(section, option, fallback=default)
            except (ValueError, AttributeError):
                # An empty or non-boolean ini value leaves the default.
                logger.warning(
                    f"Invalid boolean for config option {section}.{option}, "
                    f"using fallback.")
                value = default
        else:
            value = configs.get(section, option, fallback=default)

        if value_type is int:
            if value is None or value == "":
                typed_value = default
            else:
                try:
                    typed_value = int(value)
                except (TypeError, ValueError):
                    logger.warning(
                        f"Invalid value '{value}' for config option {section}.{option}, using fallback."
                    )
                    typed_value = default
        else:
            typed_value = value

        if empty_is_none and value == "":
            value = None
            typed_value = default

        # ---- ENV OVERRIDE (first match wins) ----
        env_value = None
        used_env_var = None

        if env_vars:
            for var in env_vars:
                env_value = os.getenv(var)
                if env_value is not None:
                    used_env_var = var
                    break

        if env_value is not None:
            if value_type is bool:
                falsy_values = ("false", "0", "no", "n", "off")
                lowered = env_value.lower()
                if lowered in TRUTHY_VALUES:
                    return True
                if lowered in falsy_values:
                    return False
                logger.warning(
                    f"Invalid value '{env_value}' for environment variable {used_env_var}, using fallback."
                )
                return typed_value

            if value_type is int:
                try:
                    return int(env_value)
                except ValueError:
                    logger.warning(
                        f"Invalid value '{env_value}' for environment variable {used_env_var}, using fallback."
                    )
                    return typed_value

            if empty_is_none and env_value == "":
                return typed_value

            return env_value

        return typed_value

    @staticmethod
    def _at_least_one(option: str, value: Optional[int]) -> int:
        """Return ``value``, or 1 (logged) when it is missing or below 1.

        Args:
            option (str): Name of the setting, for the log message.
            value (Optional[int]): The configured number.

        Returns:
            int: A number of at least 1.
        """
        if value is None or value < 1:
            logger.warning(f"{option} must be at least 1; using 1")
            return 1
        return value

    @staticmethod
    def _validate_lock_template(lock_template: str) -> None:
        """Check that a lock command template can be filled in.

        Args:
            lock_template (str): The template, for example
                ``flock -w {wait_seconds} -E {busy_exit_code} {lock_file}``.

        Raises:
            ValueError: If the template is empty, uses an unknown
                placeholder, or lacks ``{lock_file}`` or ``{busy_exit_code}``.
        """
        if not lock_template or not lock_template.strip():
            raise ValueError("slurm_lock_cmd must not be empty")
        allowed = {"wait_seconds", "busy_exit_code", "lock_file"}
        required = {"busy_exit_code", "lock_file"}
        try:
            used = {field for _, field, _, _ in
                    string.Formatter().parse(lock_template)
                    if field is not None}
        except ValueError as error:
            raise ValueError(
                f"slurm_lock_cmd {lock_template!r} is not a valid "
                f"template: {error}") from error
        if not used <= allowed or not required <= used:
            raise ValueError(
                f"slurm_lock_cmd {lock_template!r} must use {{lock_file}} "
                "and {busy_exit_code} and may use {wait_seconds}; no other "
                "placeholders are known")

    def __init__(self,
                 host=_DEFAULT_HOST,
                 user=None,
                 port=None,
                 config=None,
                 gateway=None,
                 forward_agent=None,
                 connect_timeout=None,
                 connect_kwargs=None,
                 inline_ssh_env=_DEFAULT_INLINE_SSH_ENV,
                 slurm_data_path: str = _DEFAULT_SLURM_DATA_PATH,
                 slurm_images_path: str = _DEFAULT_SLURM_IMAGES_PATH,
                 slurm_converters_path: str = _DEFAULT_SLURM_CONVERTERS_PATH,
                 slurm_model_paths: dict = None,
                 slurm_model_repos: dict = None,
                 slurm_model_images: dict = None,
                 converter_images: dict = None,
                 slurm_model_jobs: dict = None,
                 slurm_model_jobs_params: dict = None,
                 slurm_model_use_gpu: dict = None,
                 slurm_script_path: str = _DEFAULT_SLURM_GIT_SCRIPT_PATH,
                 slurm_script_repo: str = None,
                 init_slurm: bool = False,
                 track_workflows: bool = True,
                 enable_job_accounting: bool = True,
                 enable_job_progress: bool = True,
                 enable_workflow_analytics: bool = True,
                 sqlalchemy_url: str = None,
                 config_only: bool = False,
                 slurm_data_bind_path: str = None,
                 slurm_conversion_partition: str = None,
                 slurm_default_partition: str = None,
                 sacct_start_time: str = None,
                 sacct_days_ago: int = None,
                 env_file_submission: bool = False,
                 inject_gpu_flag: bool = False,
                 gpu_partition: str = None,
                 gpu_gres: str = None,
                 gpu_gpus: str = None,
                 slurm_global_job_params: list = None,
                 slurm_image_pull_via_sbatch: bool = False,
                 image_pull_cpus: str = None,
                 image_pull_mem: str = None,
                 apptainer_tmpdir: str = None,
                 apptainer_cachedir: str = None,
                 slurm_zip_cmd: str = None,
                 analytics_rebuild_start_time: str = None,
                 analytics_rebuild_days_ago: int = None,
                 image_pull_time: str = None,
                 image_pull_concurrency: int = 1,
                 image_pull_partition: str = None,
                 remote_shallow_zarr: bool = _DEFAULT_REMOTE_SHALLOW_ZARR,
                 remote_shallower_workers: int =
                 _DEFAULT_REMOTE_SHALLOWER_WORKERS,
                 remote_shallower_partition: str = None,
                 remote_shallower_mem: str = None,
                 remote_shallower_time: str = None,
                 job_status_attempts: int = DEFAULT_JOB_STATUS_ATTEMPTS,
                 job_status_retry_seconds: float =
                 DEFAULT_JOB_STATUS_RETRY_SECONDS,
                 ssh_recovery_timeout: int = DEFAULT_SSH_RECOVERY_TIMEOUT,
                 slurm_lock_cmd: str = DEFAULT_SLURM_LOCK_CMD):
        """
        Initializes a new instance of the SlurmClient class.

        It is preferable to use the `#from_config(...)` method to initialize 
        parameters from a configuration file.

        Args:
            ssh_recovery_timeout (int, optional): Window in seconds in which
                an interrupted SSH operation is retried. Defaults to 900
                (15 minutes), including when the setting is omitted. The
                same code runs with every value: 0 means no retries.
                Overridable via ``BIOMERO_SSH_RECOVERY_TIMEOUT``. Tracked
                submissions need the workflow tracker, a lock command, Slurm
                accounting (``sacct``) and writable shared storage on the
                cluster; they reserve the Slurm job name for the task.
            slurm_lock_cmd (str, optional): Template of the command that
                locks a file on the cluster before running a script, so that
                a repeated request waits for the first. The placeholders
                ``{wait_seconds}``, ``{busy_exit_code}`` and ``{lock_file}``
                are filled in, and the script is appended. Defaults to
                ``flock -w {wait_seconds} -E {busy_exit_code} {lock_file}``.
                Overridable via ``BIOMERO_SLURM_LOCK_CMD``.
            host (str, optional): The hostname or IP address of the remote 
                server. Defaults to `_DEFAULT_HOST`.
            user (str, optional): The username to use when connecting to 
                the remote server. Defaults to None, which falls back to 
                `config.user`.
            port (int, optional): The SSH port to use when connecting.
                Defaults to None, which falls back to `config.port`.
            config (str, optional): Path to the SSH config file.
                Defaults to None, which falls back to your SSH config file.
            gateway (Connection, optional): An optional gateway for connecting 
                through a jump host. Defaults to None.
            forward_agent (bool, optional): Whether to forward the local SSH 
                agent to the remote server. Defaults to None, which 
                falls back to `config.forward_agent`.
            connect_timeout (int, optional): Timeout for establishing the SSH 
                connection. Defaults to None, which falls back to 
                `config.timeouts.connect`.
            connect_kwargs (dict, optional): Additional keyword arguments for 
                the underlying SSH connection. These are passed verbatim to 
                `SSHClient.connect <paramiko.client.SSHClient.connect>`. 
                Defaults to None. 
            inline_ssh_env (bool, optional): Whether to use inline SSH 
                environment variables. This is necessary if the remote server 
                has a restricted `AcceptEnv` setting (the common default). 
                Defaults to `_DEFAULT_INLINE_SSH_ENV`.
            slurm_data_path (str, optional): The path to the directory 
                containing the data files for Slurm jobs. 
                Defaults to `_DEFAULT_SLURM_DATA_PATH`.
            slurm_images_path (str, optional): The path to the directory 
                containing the Singularity images for Slurm jobs. 
                Defaults to `_DEFAULT_SLURM_IMAGES_PATH`.
            slurm_converters_path (str, optional): The path to the directory 
                containing the Singularity images for file converters. 
                Defaults to `_DEFAULT_SLURM_CONVERTERS_PATH`.
            slurm_model_paths (dict, optional): A dictionary containing the 
                paths to the Singularity images for specific Slurm job models. 
                Defaults to None.
            slurm_model_repos (dict, optional): A dictionary containing the 
                Git repositories of Singularity images for specific Slurm 
                job models. Defaults to None.
            slurm_model_images (dict, optional): A dictionary containing the 
                DockerHub images of the Singularity images for specific 
                Slurm job models. Will be filled automatically from the 
                data in the Git repository if `init_slurm` is set to True. 
                Defaults to None.
            converter_images (dict, optional): A dictionary containing the 
                DockerHub images of the Singularity images for file converters. 
                Will default to building the converter available in this package 
                on Slurm instead if not configured. 
                Defaults to None.
            slurm_model_jobs (dict, optional): A dictionary containing 
                information about specific Slurm job models. 
                Defaults to None.
            slurm_model_jobs_params (dict, optional): A dictionary containing 
                parameters for specific Slurm job models. 
                Defaults to None.
            slurm_script_path (str, optional): The path to the directory 
                containing the Slurm job submission scripts on Slurm. 
                Defaults to `_DEFAULT_SLURM_GIT_SCRIPT_PATH`.
            slurm_script_repo (str, optional): The Git HTTPS URL for cloning 
                the repository containing the Slurm job submission scripts. 
                Defaults to None.
            init_slurm (bool, optional): Whether to set up the required structures 
                on Slurm after initiating this client. This includes creating 
                missing folders, downloading container images, cloning Git, etc. 
                This process will take some time initially but will validate 
                your setup. Defaults to False to save time.
            track_workflows (bool, optional): Whether to track workflows. 
                Defaults to True.
            enable_job_accounting (bool, optional): Whether to enable job 
                accounting. Defaults to True.
            enable_job_progress (bool, optional): Whether to track job 
                progress. Defaults to True.
            enable_workflow_analytics (bool, optional): Whether to enable 
                workflow analytics. Defaults to True.
            sqlalchemy_url (str, optional): URL for eventsourcing database 
                connection. Defaults to None, which falls back to the
                `SQLALCHEMY_URL` environment variable. `from_config()`
                resolves the ini value and the environment variable once
                and passes the result here.
            config_only (bool, optional): Whether to setup the client for 
                configuration purposes only, skipping validation and analytics 
                initialization. Defaults to False.
            slurm_data_bind_path (str, optional): Path to bind to Singularity/
                Apptainer containers via the APPTAINER_BINDPATH environment 
                variable. Required when the default data folder is not bound 
                to the container. If your HPC administrator tells you to set 
                APPTAINER_BINDPATH, configure this parameter. 
                Defaults to None (no explicit binding).
            remote_shallow_zarr (bool, optional): Normalize Zarr results on
                the cluster with the remote-shallower helper instead of
                locally. Defaults to False (local shallowing); a missing or
                empty setting leaves it off. Environment:
                BIOMERO_REMOTE_SHALLOW_ZARR.
            remote_shallower_workers (int, optional): Administrator remote-shallower
                setting; default 1. Environment: BIOMERO_REMOTE_SHALLOWER_WORKERS.
            remote_shallower_partition (str, optional): Administrator remote-shallower
                partition; otherwise slurm_default_partition, then global
                sbatch_partition, then scheduler default.
                Environment: BIOMERO_REMOTE_SHALLOWER_PARTITION.
            remote_shallower_mem (str, optional): Memory override; default None
                inherits global sbatch memory. Environment: BIOMERO_REMOTE_SHALLOWER_MEM.
            remote_shallower_time (str, optional): Time limit override; default
                None inherits global sbatch_time. Environment: BIOMERO_REMOTE_SHALLOWER_TIME.
            job_status_attempts (int, optional): How many times
                ``check_job_status`` asks ``sacct`` while it returns no job
                rows (for instance right after submitting on a busy cluster)
                before it raises. Defaults to ``DEFAULT_JOB_STATUS_ATTEMPTS``.
            job_status_retry_seconds (float, optional): Seconds to wait
                between those attempts. Defaults to
                ``DEFAULT_JOB_STATUS_RETRY_SECONDS``.
            slurm_conversion_partition (str, optional): SLURM partition to use 
                for conversion jobs when no default partition is configured on 
                your HPC. Defaults to None (use system default partition).
            slurm_default_partition (str, optional): Generic fallback SLURM
                partition appended to workflow jobs that do not already carry a
                ``--partition=`` directive (from per-workflow ``[WORKFLOWS]`` params
                or the GPU partition path). Useful on clusters without a usable
                system default partition. Overridable via
                ``BIOMERO_DEFAULT_PARTITION``. Defaults to None (no partition
                injected; system default is used).
            sacct_start_time (str, optional): Absolute start date for sacct
                job history queries, format ``YYYY-MM-DD``. Overridable via
                ``BIOMERO_SACCT_START_TIME``. Defaults to ``2023-01-01``.
            sacct_days_ago (int, optional): Rolling history window in days for
                sacct queries; overrides ``sacct_start_time`` when set.
                Overridable via ``BIOMERO_SACCT_START_DAYS_AGO``.
                Defaults to None.
            env_file_submission (bool, optional): When True, BIOMERO writes
                workflow environment variables to a per-job file and passes it
                as ``$1`` to the job script instead of relying on SSH session
                env propagation. Use when the cluster does not reliably
                forward env vars into sbatch jobs. Defaults to False.
            inject_gpu_flag (bool, optional): When True, BIOMERO uses a
                ``GPU_FLAG`` substitution in generated job scripts so CPU and
                GPU execution can be toggled at submission time via
                ``use_gpu``. Defaults to False.
            gpu_partition (str, optional): Shared fallback ``--partition``
                appended to GPU workflow submissions when ``inject_gpu_flag``
                is enabled and no per-workflow partition is configured.
                Overridable via ``BIOMERO_GPU_PARTITION``. Defaults to None.
            gpu_gres (str, optional): Shared fallback ``--gres`` resource
                appended to GPU workflow submissions (e.g. ``gpu:a100:1``).
                Mutually exclusive with ``gpu_gpus``.
                Overridable via ``BIOMERO_GPU_GRES``. Defaults to None.
            gpu_gpus (str, optional): Shared fallback ``--gpus`` resource
                appended to GPU workflow submissions (e.g. ``1`` or
                ``a100:1``). Mutually exclusive with ``gpu_gres``.
                Overridable via ``BIOMERO_GPU_GPUS``. Defaults to None.
            slurm_global_job_params (list, optional): Extra sbatch parameters
                applied to workflow, conversion, and scheduled image-pull
                submissions as fallbacks, e.g. ``[" --reservation=biomero"]``.
                More-specific job parameters always take precedence.
                Configured via ``sbatch_<key>=<value>`` keys in the ``[SLURM]``
                config section. Defaults to None (empty).
            slurm_image_pull_via_sbatch (bool, optional): When True, workflow
                and converter image pulls/builds are submitted as sbatch jobs
                instead of running directly on the login node. Defaults to
                False.
            image_pull_cpus (str, optional): CPU request for sbatch-based
                image pull jobs. Overridable via ``BIOMERO_PULL_CPUS``.
                Defaults to None, inheriting a global
                ``sbatch_cpus-per-task`` value or the scheduler default.
            image_pull_mem (str, optional): Memory request for sbatch-based
                image pull jobs. Overridable via ``BIOMERO_PULL_MEM``.
                Defaults to None, inheriting a global ``sbatch_mem`` value or
                the scheduler default.
            image_pull_time (str, optional): Time request for sbatch-based
                image pull arrays. Overrides a global ``sbatch_time`` value.
                Overridable via ``BIOMERO_PULL_TIME``. Defaults to None.
            image_pull_concurrency (int, optional): Maximum number of image
                array tasks that may run simultaneously. Overridable via
                ``BIOMERO_PULL_CONCURRENCY``. Defaults to ``1`` for backward
                compatibility with the former sequential sbatch job.
            image_pull_partition (str, optional): Partition for sbatch-based
                image pull arrays. Overrides a global ``sbatch_partition``.
                Overridable via ``BIOMERO_PULL_PARTITION``. Defaults to None.
            apptainer_tmpdir (str, optional): Exported as
                ``APPTAINER_TMPDIR`` and ``SINGULARITY_TMPDIR`` for image
                pull/build commands when set. Use when the default tmp
                location is too small. Overridable via
                ``BIOMERO_APPTAINER_TMPDIR``. Defaults to None.
            apptainer_cachedir (str, optional): Exported as
                ``APPTAINER_CACHEDIR`` and ``SINGULARITY_CACHEDIR`` for image
                pull/build commands when set. Overridable via
                ``BIOMERO_APPTAINER_CACHEDIR``. Defaults to None.
            slurm_zip_cmd (str, optional): Command used to zip job output on
                the cluster. ``zip`` (including an explicit path ending in
                ``/zip``) selects Info-ZIP syntax and the corresponding
                ``unzip`` executable; all other values retain the legacy
                7-Zip syntax. Defaults to auto-detecting ``7z`` or ``7za``.
                Overridable via ``BIOMERO_SLURM_ZIP_CMD``.
            analytics_rebuild_start_time (str, optional): Absolute cutoff date
                (``YYYY-MM-DD``) from which events are replayed when resetting
                analytics view tables. Overrides the full-history default.
                Overridable via ``BIOMERO_ANALYTICS_REBUILD_START_TIME``.
                Defaults to None (full rebuild).
            analytics_rebuild_days_ago (int, optional): Rolling cutoff window
                in days for analytics view table rebuilds. Overrides
                ``analytics_rebuild_start_time`` when both are set.
                Overridable via ``BIOMERO_ANALYTICS_REBUILD_DAYS_AGO``.
                Defaults to None (full rebuild).
        """

        super(SlurmClient, self).__init__(host,
                                          user,
                                          port,
                                          config,
                                          gateway,
                                          forward_agent,
                                          connect_timeout,
                                          connect_kwargs,
                                          inline_ssh_env)
        if ssh_recovery_timeout < 0:
            raise ValueError("ssh_recovery_timeout must be nonnegative")
        self._validate_lock_template(slurm_lock_cmd)
        self.ssh_recovery_timeout = ssh_recovery_timeout
        self.ssh_recovery_cancel = None
        self.slurm_lock_cmd = slurm_lock_cmd
        if ssh_recovery_timeout:
            self._set_connection_stage_timeouts()
        else:
            logger.debug("SSH recovery window is 0: no native connection "
                         "timeouts or keepalive are set")
        self.slurm_data_path = slurm_data_path
        self.slurm_images_path = slurm_images_path
        self.slurm_converters_path = slurm_converters_path
        self.slurm_model_paths = slurm_model_paths
        self.slurm_script_path = slurm_script_path
        self.slurm_script_repo = slurm_script_repo
        self.slurm_model_repos = slurm_model_repos
        self.slurm_model_images = slurm_model_images
        self.converter_images = converter_images
        self.slurm_model_jobs = slurm_model_jobs
        self.slurm_model_jobs_params = slurm_model_jobs_params
        self.slurm_model_use_gpu = slurm_model_use_gpu or {}
        self.slurm_data_bind_path = slurm_data_bind_path
        self.remote_shallow_zarr = remote_shallow_zarr
        self.remote_shallower_workers = self._at_least_one(
            "remote_shallower_workers", remote_shallower_workers)
        self.remote_shallower_partition = remote_shallower_partition
        self.remote_shallower_mem = remote_shallower_mem
        self.remote_shallower_time = remote_shallower_time
        self.job_status_attempts = self._at_least_one(
            "job_status_attempts", job_status_attempts)
        self.job_status_retry_seconds = max(0, job_status_retry_seconds)
        # Identity of this client as a user of the database engine. Fabric's
        # attribute proxy would store (and later deep-copy) a plain
        # assignment in its config, so set it directly on the instance.
        object.__setattr__(self, "_engine_token", EngineHolder())
        self.slurm_conversion_partition = slurm_conversion_partition
        self.slurm_default_partition = slurm_default_partition
        self.sacct_start_time = sacct_start_time
        self.sacct_days_ago = sacct_days_ago
        self.env_file_submission = env_file_submission
        self.inject_gpu_flag = inject_gpu_flag
        self.gpu_partition = gpu_partition
        if gpu_gres and gpu_gpus:
            raise ValueError(
                "gpu_gres and gpu_gpus are mutually exclusive; set one or the other, not both."
            )
        self.gpu_gres = gpu_gres
        self.gpu_gpus = gpu_gpus
        self.slurm_global_job_params = slurm_global_job_params or []
        self.slurm_image_pull_via_sbatch = slurm_image_pull_via_sbatch
        self.image_pull_cpus = image_pull_cpus
        self.image_pull_mem = image_pull_mem
        self.image_pull_time = image_pull_time
        self.image_pull_concurrency = self._at_least_one(
            "image_pull_concurrency", image_pull_concurrency)
        self.image_pull_partition = image_pull_partition
        self.apptainer_tmpdir = apptainer_tmpdir
        self.apptainer_cachedir = apptainer_cachedir
        self.slurm_zip_cmd = slurm_zip_cmd
        self.analytics_rebuild_start_time = analytics_rebuild_start_time
        self.analytics_rebuild_days_ago = analytics_rebuild_days_ago

        # Init cache; the expiry per URL pattern is set in
        # ``get_or_create_github_session``.
        self.cache = requests_cache.backends.sqlite.SQLiteCache(
            db_path="github_cache", use_temp=True)
        self.get_or_create_github_session()

        self.init_workflows()

        # from_config resolved ini and environment; a directly constructed
        # client without a URL falls back to the environment variable. Set
        # for config-only clients too: they can store the cluster status.
        self.sqlalchemy_url = (
            sqlalchemy_url or os.getenv(slurm_env.SQLALCHEMY_URL))
        if not config_only:
            self.validate(validate_slurm_setup=init_slurm)

            # Setup workflow tracking and accounting
            # Initialize the analytics settings
            self.track_workflows = track_workflows
            self.enable_job_accounting = enable_job_accounting
            self.enable_job_progress = enable_job_progress
            self.enable_workflow_analytics = enable_workflow_analytics

            # Initialize the analytics system
            self.initialize_analytics_system(reset_tables=init_slurm)
        else:
            # A normal path (OMERO.web, the cluster status monitor).
            logger.debug("Setup SlurmClient for config only")

    def _apptainer_pull_env_prefix(self) -> str:
        """Return shell env assignments for Apptainer/Singularity pull/build commands."""
        env_parts = []
        if self.apptainer_tmpdir:
            quoted_tmpdir = shlex.quote(self.apptainer_tmpdir)
            env_parts.append(f"APPTAINER_TMPDIR={quoted_tmpdir}")
            env_parts.append(f"SINGULARITY_TMPDIR={quoted_tmpdir}")
        if self.apptainer_cachedir:
            quoted_cachedir = shlex.quote(self.apptainer_cachedir)
            env_parts.append(f"APPTAINER_CACHEDIR={quoted_cachedir}")
            env_parts.append(f"SINGULARITY_CACHEDIR={quoted_cachedir}")
        if not env_parts:
            return ""
        return " ".join(env_parts) + " "

    def get_job_params(self,
                       overrides: Optional[Dict[str, Any]] = None, *,
                       excluded: Iterable[str] = (),
                       base_params: Iterable[str] = ()) -> List[str]:
        """Merge job resources, the default partition and global sbatch flags.

        The one place that combines these sources, for workflow, conversion,
        image-pull and helper jobs. For each flag the first source that sets
        it wins: ``base_params``, ``overrides``, then the default partition
        (``--partition`` only, when ``overrides`` has no partition), then the
        global ``sbatch_*`` settings. The source of every flag is logged at
        DEBUG.

        Args:
            overrides (Optional[Dict[str, Any]]): Job-specific resources by
                sbatch flag name without the dashes, e.g.
                ``{'cpus-per-task': 4}``. None and empty values are skipped.
            excluded (Iterable[str]): Flag names (without ``--``) that global
                ``sbatch_*`` settings must not add, because the caller owns
                them.
            base_params (Iterable[str]): ``--flag=value`` parameters already
                chosen by a more specific source, such as per-workflow ones.
                Surrounding whitespace is stripped; they come first.

        Returns:
            List[str]: ``--flag=value`` parameters, in the shell syntax the
                administrator configured.
        """
        overrides = dict(overrides or {})
        partition_source = "overrides"
        if not overrides.get('partition'):
            overrides['partition'] = self.slurm_default_partition
            partition_source = "slurm_default_partition"
        params = [param.strip() for param in base_params]
        present = {param.split('=', 1)[0] for param in params}
        for param in params:
            logger.debug(f"Job param {param} from base_params")
        for flag, value in overrides.items():
            if value in (None, '') or f'--{flag}' in present:
                continue
            params.append(f'--{flag}={value}')
            present.add(f'--{flag}')
            source = partition_source if flag == 'partition' else "overrides"
            logger.debug(f"Job param --{flag}={value} from {source}")
        for raw in self.slurm_global_job_params:
            param = raw.strip()
            flag = param.split('=', 1)[0]
            if flag not in present and flag.removeprefix('--') not in excluded:
                params.append(param)
                present.add(flag)
                logger.debug(f"Job param {param} from global sbatch settings")
        return params

    @staticmethod
    def _flag_value(params: List[str], flag: str) -> Optional[str]:
        """Return the value of ``--flag=value`` in ``params``, if present."""
        prefix = f'--{flag}='
        return next(
            (param[len(prefix):] for param in params
             if param.startswith(prefix)), None)

    def get_shallower_job_params(self):
        """Single-process CPU helper resources, also used for recovery jobs.

        Global ``sbatch_*`` flags that would break a single-process CPU job
        (``SHALLOWER_EXCLUDED_FLAGS``, GPU and per-task flags) are not added.
        """
        excluded = set(SHALLOWER_EXCLUDED_FLAGS)
        for raw in self.slurm_global_job_params:
            flag = raw.strip().split('=', 1)[0].removeprefix('--')
            if flag.startswith(SHALLOWER_EXCLUDED_FLAG_PREFIXES):
                excluded.add(flag)
        if self.remote_shallower_mem:
            excluded.add('mem-per-cpu')
        return self.get_job_params({
            'cpus-per-task': self.remote_shallower_workers,
            'partition': self.remote_shallower_partition,
            'mem': self.remote_shallower_mem,
            'time': self.remote_shallower_time,
        }, excluded=excluded)

    def build_sbatch_wrap_command(
            self,
            wrapped_command: str,
            *,
            job_name: str,
            output_path: str,
            job_params: Optional[List[str]] = None) -> str:
        """Build an ``sbatch --wrap`` command that honours the site defaults.

        Args:
            wrapped_command (str): The shell command the job runs.
            job_name (str): Slurm job name.
            output_path (str): Remote path of the job log; may contain Slurm
                filename patterns such as ``%j``.
            job_params (Optional[List[str]]): Resource flags; defaults to
                ``get_job_params()``, which applies the configured default
                partition and global ``sbatch_*`` parameters, except the flags
                this method sets itself (``SBATCH_WRAP_OWNED_FLAGS``).

        Returns:
            str: The ``sbatch`` command, printing the job ID on submission.
        """
        if job_params is None:
            job_params = self.get_job_params(
                excluded=SBATCH_WRAP_OWNED_FLAGS)
        return (f"sbatch --parsable --export=NONE "
                f"{' '.join(job_params)} "
                f"--job-name={shlex.quote(job_name)} "
                f"--output={shlex.quote(output_path)} "
                f"--wrap={shlex.quote(wrapped_command)}")

    def _build_image_pull_sbatch_command(
            self,
            script_path: str,
            manifest_path: str,
            status_dir: str,
            task_count: int) -> str:
        """Build the scheduler command for one bounded image-pull array.

        The job parameters come from ``get_job_params``, like workflow jobs:
        explicit ``image_pull_*`` resources win, then the default partition,
        then the global ``sbatch_*`` values, then the scheduler default. The
        array-owned flags are set here and ignore globals.

        Args:
            script_path (str): Remote path of the pull script.
            manifest_path (str): Remote path of the image manifest.
            status_dir (str): Remote folder for status files and job logs.
            task_count (int): Number of images, one array task each.

        Returns:
            str: The ``sbatch`` command, printing the array job ID.

        Raises:
            ValueError: If ``task_count`` is less than 1.
        """
        if task_count < 1:
            raise ValueError("task_count must be at least 1")

        resource_params = self.get_job_params({
            "cpus-per-task": self.image_pull_cpus,
            "mem": self.image_pull_mem,
            "time": self.image_pull_time,
            "partition": self.image_pull_partition,
        }, excluded=IMAGE_PULL_ARRAY_FLAGS)
        # Without a CPU allocation SquashFS is limited to one process.
        squashfs_processes = (
            self._flag_value(resource_params, "cpus-per-task") or "1")
        logger.info(f"Image pull job resources: {resource_params}, "
                    f"{squashfs_processes} SquashFS process(es)")
        array_params = [
            f"--array=0-{task_count - 1}%{self.image_pull_concurrency}",
            f"--job-name={IMAGE_PULL_JOB_NAME}",
            f"--export=ALL,BIOMERO_PULL_CPUS={squashfs_processes}",
            f"--output={posixpath.join(status_dir, 'pull-image-%A_%a.log')}",
        ]
        script_args = " ".join(shlex.quote(value or "") for value in (
            script_path, manifest_path, status_dir,
            self.apptainer_tmpdir, self.apptainer_cachedir))
        return (f"sbatch --parsable {' '.join(resource_params + array_params)}"
                f" {script_args}")

    @staticmethod
    def _parse_image_pull_status(status_output: str) -> Dict[str, Any]:
        """Parse fixed-column per-image status records from the cluster."""
        images = []
        counts = {"READY": 0, "RUNNING": 0, "FAILED": 0}
        for raw_line in status_output.splitlines():
            if not raw_line.strip():
                continue
            fields = raw_line.split("\t", 6)
            if len(fields) != 7:
                logger.warning(f"Ignoring malformed image status: {raw_line}")
                continue
            kind, name, version, state, exit_code, reason, destination = fields
            if state not in counts:
                logger.warning(f"Ignoring unknown image state: {state}")
                continue
            parsed_exit = None
            if exit_code:
                try:
                    parsed_exit = int(exit_code)
                except ValueError:
                    parsed_exit = None
            images.append({
                "kind": kind,
                "name": name,
                "version": version,
                "state": state,
                "exit_code": parsed_exit,
                "reason": reason,
                "destination": destination,
            })
            counts[state] += 1
        return {"counts": counts, "images": images}

    def initialize_analytics_system(self, reset_tables=False):
        """
        Initialize the analytics system based on the analytics configuration
        passed to the constructor.

        Args:
            reset_tables (bool): If True, drops and recreates all views.
        """
        # Get persistence settings, prioritize environment variables
        persistence_module = os.getenv(
            "PERSISTENCE_MODULE", "eventsourcing_sqlalchemy")
        if persistence_module != "eventsourcing_sqlalchemy":
            raise NotImplementedError(
                f"Can't handle {persistence_module}. Currently only supports 'eventsourcing_sqlalchemy' as PERSISTENCE_MODULE")

        sqlalchemy_url = self.sqlalchemy_url
        if not sqlalchemy_url:
            raise ValueError(
                "SQLALCHEMY_URL must be set either in init, config ('sqlalchemy_url') or as an environment variable.")

        # Build the system based on the analytics configuration
        pipes = []
        runner = None
        if self.track_workflows:
            # Add JobAccounting to the pipeline if enabled
            if self.enable_job_accounting:
                pipes.append([WorkflowTracker, JobAccounting])

            # Add JobProgress to the pipeline if enabled
            if self.enable_job_progress:
                pipes.append([WorkflowTracker, JobProgress])
                pipes.append([WorkflowTracker, WorkflowProgress])

            # Add WorkflowAnalytics to the pipeline if enabled
            if self.enable_workflow_analytics:
                pipes.append([WorkflowTracker, WorkflowAnalytics])

            # Add onlys WorkflowTracker if no listeners are enabled
            if not pipes:
                pipes = [[WorkflowTracker]]

            system = System(pipes=pipes)
            scoped_session_topic = EngineManager.acquire(
                self._engine_token, sqlalchemy_url=sqlalchemy_url)
            runner = SingleThreadedRunner(system, env={
                'SQLALCHEMY_SCOPED_SESSION_TOPIC': scoped_session_topic,
                'PERSISTENCE_MODULE': persistence_module})
            runner.start()
            self.workflowTracker = runner.get(WorkflowTracker)
        else:  # turn off persistence, override
            logger.warning(
                "Tracking workflows is disabled. No-op WorkflowTracker will be used.")
            self.workflowTracker = NoOpWorkflowTracker()

        self.setup_listeners(runner, reset_tables)

    def setup_listeners(self, runner, reset_tables):
        # Only when people run init script, we just drop and rebuild.
        self.get_listeners(runner)

        # Optionally drop and recreate tables
        if reset_tables:
            logger.info("Resetting view tables.")
            tables = []
            # gather the listener tables
            listeners = [self.jobAccounting,
                         self.jobProgress,
                         self.wfProgress,
                         self.workflowAnalytics]
            for listener in listeners:
                if not isinstance(listener, NoOpWorkflowTracker):
                    tables.append(listener.recorder.tracking_table_name)
                    tables.append(listener.recorder.events_table_name)
            runner.stop()
            # gather the view tables
            tables.append(TaskExecution.__tablename__)
            tables.append(JobProgressView.__tablename__)
            tables.append(WorkflowProgressView.__tablename__)
            tables.append(JobView.__tablename__)
            with EngineManager.get_session() as session:
                try:
                    # Begin a transaction
                    for table in tables:
                        # Drop the table if it exists
                        logger.info(f"Dropping table {table}")
                        drop_table_sql = text(f'DROP TABLE IF EXISTS {table}')
                        session.execute(drop_table_sql)
                    # Only when people run init script, we just drop and rebuild.
                    session.commit()
                    logger.info("Dropped view tables successfully")
                except IntegrityError as e:
                    logger.error(e)
                    session.rollback()
                    raise Exception(
                        f"Error trying to reset the view tables: {e}")

            EngineManager.close_engine()  # close current sql session
            # restart runner, listeners and recreate views
            self.initialize_analytics_system(reset_tables=False)
            # Update the view tables again, optionally from a cutoff event ID
            start_id = self._find_analytics_start_id()
            listeners = [self.jobAccounting,
                         self.jobProgress,
                         self.wfProgress,
                         self.workflowAnalytics]
            for listener in listeners:
                if listener:
                    self.bring_listener_uptodate(listener, start=start_id)

    def get_listeners(self, runner):
        if self.track_workflows and self.enable_job_accounting:
            self.jobAccounting = runner.get(JobAccounting)
        else:
            self.jobAccounting = NoOpWorkflowTracker()

        if self.track_workflows and self.enable_job_progress:
            self.jobProgress = runner.get(JobProgress)
            self.wfProgress = runner.get(WorkflowProgress)
        else:
            self.jobProgress = NoOpWorkflowTracker()
            self.wfProgress = NoOpWorkflowTracker()

        if self.track_workflows and self.enable_workflow_analytics:
            self.workflowAnalytics = runner.get(WorkflowAnalytics)
        else:
            self.workflowAnalytics = NoOpWorkflowTracker()

    def _find_analytics_start_id(self) -> int:
        """Return the lowest event ID to start replaying from when rebuilding
        analytics view tables, based on ``analytics_rebuild_days_ago`` or
        ``analytics_rebuild_start_time`` configuration.

        Priority (low to high):
        1. ``analytics_rebuild_start_time`` — absolute date string ``YYYY-MM-DD``
        2. ``analytics_rebuild_days_ago`` — rolling window in days (overrides absolute)
        Both default to ``None``, meaning replay from event ID 1 (full rebuild).

        The timestamp is decoded from the eventsourcing JSON state blob:
        ``{"timestamp": {"_type_": "datetime_iso", "_data_": "<iso-string>"}, ...}``

        Returns:
            int: The event ID to pass as ``start`` to ``pull_and_process``.
                 Returns 1 if no cutoff is configured or if the query fails.
        """
        cutoff = None
        if self.analytics_rebuild_start_time is not None:
            cutoff = self.analytics_rebuild_start_time
        if self.analytics_rebuild_days_ago is not None:
            cutoff = (
                datetime.now(tz=timezone.utc)
                - timedelta(days=int(self.analytics_rebuild_days_ago))
            ).strftime("%Y-%m-%dT%H:%M:%S+00:00")

        if cutoff is None:
            return 1

        try:
            with EngineManager.get_session() as session:
                result = session.execute(
                    text(
                        "SELECT MIN(id) FROM workflowtracker_events "
                        "WHERE (convert_from(state, 'UTF8')::json->>'timestamp')"
                        "::json->>'_data_' >= :cutoff"
                    ),
                    {"cutoff": cutoff},
                ).scalar()
            start_id = int(result) if result is not None else 1
            logger.info(
                f"Analytics rebuild cutoff: {cutoff} → starting from event ID {start_id}"
            )
            return start_id
        except Exception as e:
            logger.warning(
                f"Could not determine analytics rebuild start ID from cutoff "
                f"'{cutoff}': {e}. Falling back to full rebuild (start=1)."
            )
            return 1

    def bring_listener_uptodate(self, listener, start=1):
        with EngineManager.get_session() as session:
            try:
                # Begin a transaction
                listener.pull_and_process(
                    # Our start ID is inclusive; the follower's cursor is not.
                    leader_name=WorkflowTracker.__name__,
                    start=max(0, start - 1))
                session.commit()
            except (IntegrityError, ESIntegrityError) as e:
                session.rollback()
                error_msg = str(e).lower()
                if 'unique constraint' in error_msg or 'duplicate key' in error_msg or isinstance(e, ESIntegrityError):
                    # Already processed by another worker - this is expected and harmless.
                    # The listener is already up to date.
                    logger.debug(
                        f"Listener already up to date (notification already processed): {e}")
                else:
                    logger.warning(
                        f"Database conflict in bring_listener_uptodate (non-unique): {e}")

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Close the connection and release the database engine.

        The engine is disposed with the last client that holds it (see
        ``EngineManager.release``). Only leaving the ``with`` block releases
        it: ``close()`` alone does not. A failure while releasing is logged
        and never replaces an exception from closing the connection.
        """
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            try:
                EngineManager.release(self._engine_token)
            except Exception:
                logger.exception("Could not release the database engine")

    def init_workflows(self, force_update: bool = False):
        """
        Retrieves the required info for the configured workflows from github.
        It will fill `slurm_model_images` with dockerhub links.

        Args:
            force_update (bool): Will overwrite already given paths
                in `slurm_model_images`

        """
        if not self.slurm_model_images:
            self.slurm_model_images = {}
        if not self.slurm_model_repos:
            logger.warning("No workflows configured!")
            self.slurm_model_repos = {}
            # skips the setup
        for workflow in self.slurm_model_repos.keys():
            if workflow not in self.slurm_model_images or force_update:
                descriptor = self.generic_descriptor_from_github(workflow)
                logger.debug('%s: %s', workflow, descriptor)
                image = descriptor['container-image']['image']
                self.slurm_model_images[workflow] = image

    def setup_slurm(self) -> Optional[int]:
        """Create the cluster setup and return the image array job ID.

        The remote shallower helper image is not part of this setup: its
        caller names it. A caller that wants it adds
        ``remote_shallower.image_spec(client, image)`` to the specifications
        it passes to ``setup_container_images(extra_image_specs=...)``, as the
        Slurm Init script does.

        Returns:
            Optional[int]: The Slurm array job ID, or None if nothing was
                submitted to Slurm.
        """
        if not self.validate():
            raise SSHException("Failure in connecting to Slurm cluster")
        self.check_remote_commands_available()
        self.setup_directories()
        self.setup_job_scripts()
        converter_specs = self.prepare_converters()
        return self.setup_container_images(extra_image_specs=converter_specs)

    @staticmethod
    def _lock_executable(lock_template: str) -> str:
        """Return the program a lock command template starts with."""
        return shlex.split(lock_template)[0]

    def check_remote_commands_available(self) -> List[str]:
        """Check that the cluster has the commands that recovery relies on.

        Tracked submissions, result archives and input extraction repeat
        safely after a lost connection only with a lock command
        (``slurm_lock_cmd``, ``flock`` by default) and with Slurm accounting
        (``sacct``), which finds a job whose submission reply was lost. With
        Info-ZIP as ``slurm_zip_cmd``, extraction also needs ``mktemp`` and a
        ``find`` with ``-cnewer`` (GNU findutils; only the presence of
        ``find`` is checked). A missing command is logged as a WARNING and
        does not stop the setup.

        Returns:
            List[str]: The executables that were not found.
        """
        required_commands = {
            "lock command (slurm_lock_cmd)":
                self._lock_executable(self.slurm_lock_cmd),
            "Slurm accounting (sacct)": "sacct",
        }
        if self._uses_infozip():
            # Info-ZIP extraction compares change times of the extracted files
            # with a marker file (see ``_guard_partial_match``).
            required_commands["Info-ZIP extraction marker (mktemp)"] = "mktemp"
            required_commands["Info-ZIP extraction check (find)"] = "find"
        missing = []
        for purpose, executable in required_commands.items():
            check_cmd = f"command -v {shlex.quote(executable)}"
            result = self.run_commands(
                [check_cmd], warn=True, log_stdout=False)
            if result.ok:
                logger.debug(f"Found {executable} for the {purpose}")
                continue
            missing.append(executable)
            logger.warning(
                f"{executable} is not available on the Slurm cluster: the "
                f"{purpose} is required, and tracked job submissions, input "
                "extraction and result archive creation will fail until it "
                "is installed or slurm_lock_cmd / BIOMERO_SLURM_LOCK_CMD "
                "names an equivalent tool")
        return missing

    @staticmethod
    def _image_status_record(spec: Dict[str, str], state: str,
                             exit_code: str = "",
                             reason: str = "") -> str:
        """Format one tab-separated image status line (see ``_parse_image_pull_status``)."""
        reason = reason.replace("\t", " ").replace("\r", " ").replace(
            "\n", " ")[:240]
        return "\t".join([
            spec["kind"], spec["name"], spec["version"], state,
            str(exit_code), reason, spec["destination"],
        ]) + "\n"

    @staticmethod
    def _render_image_manifest(specs: List[Dict[str, str]]) -> str:
        """Render the tab-separated manifest that ``pull_images.sh`` reads.

        The columns are read by position in ``resources/pull_images.sh``.

        Raises:
            ValueError: If a value contains a tab or newline, or two images
                share a destination.
        """
        columns = (
            "kind", "name", "version", "source_type", "source",
            "destination")
        rows = ["\t".join(columns)]
        destinations = set()
        for spec in specs:
            values = [str(spec[column]) for column in columns]
            if any("\t" in value or "\n" in value or "\r" in value
                   for value in values):
                raise ValueError("Image manifest values cannot contain tabs or newlines")
            if spec["destination"] in destinations:
                raise ValueError(
                    f"Duplicate image destination: {spec['destination']}")
            destinations.add(spec["destination"])
            rows.append("\t".join(values))
        return "\n".join(rows) + "\n"

    def _workflow_image_specs(self) -> List[Dict[str, str]]:
        """Describe the image to pull for each configured workflow."""
        specs = []
        for workflow, configured_image in (self.slurm_model_images or {}).items():
            image = configured_image
            image_tag, image_name = self.parse_docker_image_version(image)
            if image_tag:
                image = image_name
                version = image_tag
            else:
                repo = self.slurm_model_repos[workflow]
                _, version = self.extract_parts_from_url(repo)
                if version == "master":
                    version = "latest"
            filename = f"{posixpath.basename(image)}_{version}.sif"
            specs.append({
                "kind": "workflow",
                "name": workflow,
                "version": version,
                "source_type": "registry",
                "source": image,
                "destination": posixpath.join(
                    self.slurm_images_path,
                    self.slurm_model_paths[workflow], filename),
            })
        return specs

    def _partition_existing_images(
            self, specs: List[Dict[str, str]]
            ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        """Return already-valid and pending specs without building on login.

        Raises:
            SSHException: If the cluster did not answer for every image, so
                no image can end up neither ready nor pending.
        """
        if not specs:
            return [], []
        commands = []
        for spec in specs:
            destination = shlex.quote(spec["destination"])
            commands.append(
                "container_runtime=$(command -v apptainer 2>/dev/null || "
                "command -v singularity 2>/dev/null || true); "
                f"if [ -n \"$container_runtime\" ] && [ -s {destination} ] "
                f"&& \"$container_runtime\" inspect {destination} "
                ">/dev/null 2>&1; then echo READY; else echo PENDING; fi")
        results = self.run_commands_split_out(commands)
        if len(results) != len(specs):
            raise SSHException(
                f"Checked {len(specs)} images on Slurm but got "
                f"{len(results)} answers; not submitting, so that no image "
                f"is dropped")
        ready = []
        pending = []
        for spec, result in zip(specs, results):
            (ready if result.strip() == "READY" else pending).append(spec)
        return ready, pending

    def _publish_ready_images(self, ready: List[Dict[str, str]],
                              status_dir: str):
        """Record the images that already exist as READY in the status folder."""
        if not ready:
            return
        ready_status = "".join(
            self._image_status_record(
                spec, "READY", "0", "existing SIF validated")
            for spec in ready)
        self.put(io.StringIO(ready_status),
                 posixpath.join(status_dir, "existing.status"))

    def _stage_image_pull_files(self, pending: List[Dict[str, str]],
                                status_dir: str) -> Tuple[str, str]:
        """Upload the pull script and manifest, and mark each image RUNNING.

        Returns:
            Tuple[str, str]: The remote script path and manifest path.
        """
        manifest_path = posixpath.join(status_dir, "manifest.tsv")
        self.put(io.StringIO(self._render_image_manifest(pending)),
                 manifest_path)
        script_path = posixpath.join(self.slurm_script_path, "pull_images.sh")
        template_script = files("resources").joinpath("pull_images.sh")
        with template_script.open("r") as source_file:
            self.put(io.StringIO(source_file.read()), script_path)
        for index, spec in enumerate(pending):
            self.put(io.StringIO(self._image_status_record(
                spec, "RUNNING", "", "submitted; waiting for array task")),
                posixpath.join(status_dir, f"status-{index}.status"))
        return script_path, manifest_path

    def _submit_image_pull_job(self, script_path: str, manifest_path: str,
                               status_dir: str, task_count: int) -> int:
        """Submit the image pull array to Slurm and return its job ID.

        Raises:
            SSHException: If the submission fails or prints no job ID.
        """
        command = self._build_image_pull_sbatch_command(
            script_path, manifest_path, status_dir, task_count)
        result = self.run_commands([command])
        if not result.ok:
            raise SSHException(result)
        array_job_id = self.extract_job_id(result)
        if array_job_id < 0:
            raise SSHException(
                f"Unable to parse image array ID from: {result.stdout}")
        return array_job_id

    def _launch_direct_image_pulls(self, script_path: str, manifest_path: str,
                                   status_dir: str, task_count: int,
                                   submission_id: str):
        """Start one background pull per image on the login node.

        Raises:
            SSHException: If starting the pulls fails.
        """
        commands = []
        for index in range(task_count):
            logfile = posixpath.join(
                status_dir, f"pull-image-direct_{index}.log")
            commands.append(
                "nohup env "
                f"BIOMERO_PULL_CPUS={shlex.quote(self.image_pull_cpus or '1')} "
                f"SLURM_ARRAY_TASK_ID={index} "
                f"SLURM_ARRAY_JOB_ID=direct-{submission_id} "
                f"bash {shlex.quote(script_path)} "
                f"{shlex.quote(manifest_path)} {shlex.quote(status_dir)} "
                f"{shlex.quote(self.apptainer_tmpdir or '')} "
                f"{shlex.quote(self.apptainer_cachedir or '')} "
                f"> {shlex.quote(logfile)} 2>&1 </dev/null &")
        # Each command already ends with '&'; '& ;' is invalid Bash.
        result = self.run_commands(commands, sep="\n")
        if not result.ok:
            raise SSHException(result)

    def _publish_latest_submission(self, status_root: str, status_dir: str,
                                   metadata: str, submission_id: str):
        """Record the submission metadata and atomically point ``latest`` at it.

        Raises:
            SSHException: If the pointer cannot be replaced.
        """
        self.put(io.StringIO(metadata),
                 posixpath.join(status_dir, "submission.meta"))
        latest_tmp = posixpath.join(status_root, f"latest.tmp.{submission_id}")
        self.put(io.StringIO(status_dir + "\n"), latest_tmp)
        result = self.run_commands([
            f"mv {shlex.quote(latest_tmp)} "
            f"{shlex.quote(posixpath.join(status_root, 'latest'))}"])
        if not result.ok:
            raise SSHException(result)

    def _prune_image_pull_status(self, status_root: str, status_dir: str):
        """Remove the status folders of submissions older than the retention.

        The folder of the current submission is never removed. This is best
        effort after a successful submission: a failure, including a lost
        connection, is logged as a warning and does not fail it.
        """
        logger.info(f"Removing image pull status folders in {status_root} "
                    f"older than {IMAGE_PULL_STATUS_RETENTION_DAYS} days")
        try:
            result = self.run_commands([
                f"find {shlex.quote(status_root)} -mindepth 1 -maxdepth 1 "
                f"-type d -mtime +{IMAGE_PULL_STATUS_RETENTION_DAYS} "
                f"! -name {shlex.quote(posixpath.basename(status_dir))} "
                f"-exec rm -rf {{}} +"],
                warn=True)
            failure = None if result.ok else result.stderr
        except Exception as error:
            failure = error
        if failure is not None:
            logger.warning(f"Could not remove old image pull status folders "
                           f"in {status_root}: {failure}")

    def _submit_image_pull_array(
            self, specs: List[Dict[str, str]]) -> Optional[int]:
        """Stage and submit image work, returning the Slurm array ID.

        Images that are already valid are recorded as READY; the others are
        pulled by an sbatch array, or by background processes on the login
        node when ``slurm_image_pull_via_sbatch`` is off. The submission gets
        its own status folder, which ``get_image_pull_status`` reads through
        the ``latest`` pointer.

        Args:
            specs (List[Dict[str, str]]): The images to make available.

        Returns:
            Optional[int]: The array job ID; None when nothing is submitted
                to Slurm.

        Raises:
            SSHException: If staging or submitting fails.
        """
        if not specs:
            return None
        ready, pending = self._partition_existing_images(specs)
        submission_id = uuid4().hex
        status_root = posixpath.join(self.slurm_script_path,
                                     IMAGE_PULL_STATUS_DIR)
        status_dir = posixpath.join(status_root, submission_id)
        result = self.run_commands([f"mkdir -p {shlex.quote(status_dir)}"])
        if not result.ok:
            raise SSHException(result)

        self._publish_ready_images(ready, status_dir)
        script_path, manifest_path = self._stage_image_pull_files(
            pending, status_dir)
        array_job_id = None
        if pending and self.slurm_image_pull_via_sbatch:
            array_job_id = self._submit_image_pull_job(
                script_path, manifest_path, status_dir, len(pending))
        elif pending:
            self._launch_direct_image_pulls(
                script_path, manifest_path, status_dir, len(pending),
                submission_id)
        else:
            logger.info("All images already exist; nothing to pull")

        metadata = (
            f"submission_id\t{submission_id}\n"
            f"array_job_id\t{array_job_id or ''}\n"
            f"expected\t{len(specs)}\n"
            f"pending\t{len(pending)}\n")
        self._publish_latest_submission(
            status_root, status_dir, metadata, submission_id)
        self._prune_image_pull_status(status_root, status_dir)
        logger.info(
            f"Image initialization submission {submission_id}: "
            f"{len(ready)} ready, {len(pending)} pending, "
            f"array {array_job_id}")
        return array_job_id

    def get_image_pull_status(self) -> Dict[str, Any]:
        """Return structured status for the most recent image submission."""
        status_root = posixpath.join(self.slurm_script_path,
                                     IMAGE_PULL_STATUS_DIR)
        command = (
            f"latest=$(cat {shlex.quote(posixpath.join(status_root, 'latest'))} "
            "2>/dev/null) || exit 0; "
            "for status in \"$latest\"/*.status; do "
            "[ -f \"$status\" ] && cat \"$status\"; done")
        result = self.run_commands([command])
        if not result.ok:
            raise SSHException(result)
        return self._parse_image_pull_status(result.stdout)

    def setup_container_images(
            self, extra_image_specs: List[Dict[str, str]] = None
            ) -> Optional[int]:
        """Create workflow image directories and submit one combined array.

        This is a submission of its own: ``get_image_pull_status`` reports
        only the most recent one, so pass the converter images as
        ``extra_image_specs`` (see ``prepare_converters``) to track them
        together, as ``setup_slurm`` does.

        Args:
            extra_image_specs (List[Dict[str, str]], optional): More images
                to make available next to the workflow images.

        Returns:
            Optional[int]: The Slurm array job ID, or None if nothing was
                submitted to Slurm.
        """
        directories = [
            posixpath.join(self.slurm_images_path, path)
            for path in (self.slurm_model_paths or {}).values()]
        if directories:
            quoted = " ".join(shlex.quote(path) for path in directories)
            result = self.run_commands([f"mkdir -p {quoted}"])
            if not result.ok:
                raise SSHException(result)
        specs = self._workflow_image_specs()
        specs.extend(extra_image_specs or [])
        return self._submit_image_pull_array(specs)

    def list_available_converter_versions(self) -> Dict:
        """
        Note, assumes you use versioned converters.
        Will return a dict with a version of each converter on your Slurm.
        However, doesn't work properly with unversioned sif.
        """
        cmd = self._CONVERTER_VERSION_CMD.format(
            converter_path=self.slurm_converters_path)
        r = self.run_commands([cmd])
        result_dict = {}
        if r.ok:
            # Iterate over each line in the output
            for line in r.stdout.splitlines():
                if not line.strip():
                    continue
                # Split the line into key and version
                key, version = line.rsplit(' ', 1)
                # Check if the key already exists in the dictionary
                if key in result_dict:
                    # Append the version to the existing list
                    result_dict[key].append(version)
                else:
                    # Create a new list with the version
                    result_dict[key] = [version]
        return result_dict

    def shallow_results_on_slurm(self, data_path, workflow_id, canonical_inputs,
                                 *, helper_image, heartbeat=None):
        """Run/adopt optional CPU shallowing before result archiving.

        The whole run is repeated within the SSH recovery window after a lost
        connection, so every step inside it must be safe to repeat: it adopts
        the recorded job or submits through ``submit_job_once``.

        ``helper_image`` is the helper image (``repository:tag``) that Slurm
        Init installed; the caller names it. When it is not installed, remote
        shallowing is skipped and a WARNING tells the administrator to run
        Slurm Init; images are never installed during a workflow.

        ``heartbeat`` is a caller-owned no-argument callback invoked during
        job waits.
        """
        from .remote_shallower import shallow_workflow_results
        if heartbeat is not None and not callable(heartbeat):
            raise TypeError('heartbeat must be callable')
        return ssh_recovery.retry(
            self, lambda: shallow_workflow_results(
                self, data_path, workflow_id, canonical_inputs, heartbeat,
                image=helper_image),
            "remote shallowing", heartbeat=heartbeat)

    def get_remote_shallower_receipts(self, workflow_id, canonical_inputs):
        """Read trusted completed receipts from event-sourced helper tasks."""
        from .remote_shallower import completed_receipts
        return completed_receipts(self, workflow_id, canonical_inputs)

    def prepare_converters(self) -> List[Dict[str, str]]:
        """Stage converter runtime files and return their image specifications."""
        convert_cmds = []
        if self.slurm_converters_path:
            convert_cmds.append(f"mkdir -p \"{self.slurm_converters_path}\"")
        r = self.run_commands(convert_cmds)
        if not r.ok:
            raise SSHException(r)

        # copy generic job array script over to slurm
        convert_script_file = "convert_job_array.sh"
        convert_job_local = files("resources").joinpath(
            convert_script_file)
        
        optional_env = ""
        if self.env_file_submission:
            optional_env = (
                'BIOMERO_ENV_FILE="${1:-}"\n'
                'if [ -n "$BIOMERO_ENV_FILE" ] && [ -f "$BIOMERO_ENV_FILE" ]; then\n'
                '    . "$BIOMERO_ENV_FILE"\n'
                'fi'
            )
        substitutes = {
            'OPTIONAL_ENV': optional_env,
        }
        with convert_job_local.open('r') as f:
            src = Template(f.read())
            convert_script = src.safe_substitute(substitutes)
            logger.debug(f"substituted: {convert_script}")

        convert_script_remote = f"{self.slurm_script_path}/{convert_script_file}"
        _ = self.put(local=io.StringIO(convert_script),
                     remote=convert_script_remote)

        specs = []
        if self.converter_images:
            for path, image in self.converter_images.items():
                version, image = self.parse_docker_image_version(image)
                if version:
                    chosen_converter = f"convert_{path}_{version}.sif"
                else:
                    version = 'latest'
                    logger.warning(
                        f"Pulling 'latest' as no version was provided for {image}")
                    chosen_converter = f"convert_{path}_latest.sif"
                specs.append({
                    "kind": "converter",
                    "name": path,
                    "version": version,
                    "source_type": "registry",
                    "source": image,
                    "destination": posixpath.join(
                        self.slurm_converters_path, chosen_converter),
                })
        else:
            convert_name = "convert_zarr_to_tiff"
            convert_py = f"{convert_name}.py"
            convert_script_local = files("resources").joinpath(
                convert_py)
            convert_def = f"{convert_name}.def"
            convert_def_local = files("resources").joinpath(
                convert_def)
            _ = self.put(local=convert_script_local,
                         remote=self.slurm_converters_path)
            _ = self.put(local=convert_def_local,
                         remote=self.slurm_converters_path)
            specs.append({
                "kind": "converter",
                "name": "zarr_to_tiff",
                "version": "latest",
                "source_type": "definition",
                "source": posixpath.join(
                    self.slurm_converters_path, convert_def),
                "destination": posixpath.join(
                    self.slurm_converters_path,
                    f"{convert_name}_latest.sif"),
            })
        return specs

    def setup_converters(self) -> Optional[int]:
        """Stage converters and submit them through the shared image runner.

        This is a submission of its own: ``get_image_pull_status`` reports
        only the most recent one. ``setup_slurm`` submits converters and
        workflow images together.

        Returns:
            Optional[int]: The Slurm array job ID, or None if nothing was
                submitted to Slurm.
        """
        return self._submit_image_pull_array(self.prepare_converters())

    def setup_job_scripts(self):
        """
        Sets up job scripts for Slurm operations.

        This function either clones a Git repository containing job scripts
        into the specified script path or generates scripts locally if no repository
        is provided.

        Raises:
            SSHException: If there is an issue executing Git commands or generating scripts.
        """
        if self.slurm_script_repo and self.slurm_script_path:
            # git clone into script path
            env = {
                "REPOSRC": f"\"{self.slurm_script_repo}\"",
                "LOCALREPO": f"\"{self.slurm_script_path}\""
            }
            # Cleanup the existing folder first
            cleanup_first = 'rm -rf "$LOCALREPO"'
            cmd = 'git clone "$REPOSRC" "$LOCALREPO" 2> /dev/null'
            r = self.run_commands([cleanup_first, cmd], env)
            if not r.ok:
                raise SSHException(r)
        elif self.slurm_script_path:
            # generate scripts
            self.update_slurm_scripts(generate_jobs=True)

    def setup_directories(self):
        """
        Creates necessary directories for Slurm operations.

        This function creates directories for data storage, scripts, and workflows
        as specified in the SlurmClient object.

        Raises:
            SSHException: If there is an issue executing directory creation commands.
        """
        dir_cmds = []
        # a. data
        if self.slurm_data_path:
            dir_cmds.append(f"mkdir -p \"{self.slurm_data_path}\"")
            # b. scripts
        if self.slurm_script_path:
            dir_cmds.append(f"mkdir -p \"{self.slurm_script_path}\"")
            # c. workflows
        if self.slurm_images_path:
            dir_cmds.append(f"mkdir -p \"{self.slurm_images_path}\"")
        # d. apptainer tmp/cache dirs (used during image pulls)
        if self.apptainer_tmpdir:
            dir_cmds.append(f"mkdir -p {shlex.quote(self.apptainer_tmpdir)}")
        if self.apptainer_cachedir:
            dir_cmds.append(f"mkdir -p {shlex.quote(self.apptainer_cachedir)}")
        r = self.run_commands(dir_cmds)
        if not r.ok:
            raise SSHException(r)

    @classmethod
    def _parse_ssh_config(
            cls, configs: configparser.ConfigParser) -> SshSettings:
        """Parse the SSH connection and recovery settings.

        ``host`` and ``inline_ssh_env`` are read from ``[SSH]``;
        ``ssh_recovery_timeout`` is read from ``[SLURM]`` and can be
        overridden by its environment variable.

        Args:
            configs (configparser.ConfigParser): The loaded configuration.

        Returns:
            SshSettings: The parsed settings, with defaults for missing
                options.
        """
        return SshSettings(
            host=cls._get_config_value(
                configs,
                section="SSH",
                option="host",
                default=cls._DEFAULT_HOST,
            ),
            ssh_recovery_timeout=cls._get_config_value(
                configs,
                section="SLURM",
                option="ssh_recovery_timeout",
                default=DEFAULT_SSH_RECOVERY_TIMEOUT,
                env_vars=cls._CONFIG_ENV_VARS[("SLURM", "ssh_recovery_timeout")],
                value_type=int,
            ),
            inline_ssh_env=cls._get_config_value(
                configs,
                section="SSH",
                option="inline_ssh_env",
                default=cls._DEFAULT_INLINE_SSH_ENV,
                value_type=bool,
            ),
        )

    @classmethod
    def _parse_remote_shallower_config(
            cls, configs: configparser.ConfigParser
            ) -> RemoteShallowerSettings:
        """Parse the remote shallower helper settings from ``[SLURM]``.

        Each option can be overridden by its environment variable. Empty
        partition, memory and time values mean the Slurm default (None).

        Args:
            configs (configparser.ConfigParser): The loaded configuration.

        Returns:
            RemoteShallowerSettings: The parsed settings, with defaults for
                missing options.
        """
        return RemoteShallowerSettings(
            remote_shallow_zarr=cls._get_config_value(
                configs,
                section="SLURM",
                option="remote_shallow_zarr",
                default=cls._DEFAULT_REMOTE_SHALLOW_ZARR,
                env_vars=cls._CONFIG_ENV_VARS[("SLURM", "remote_shallow_zarr")],
                value_type=bool,
            ),
            remote_shallower_workers=cls._get_config_value(
                configs,
                section="SLURM",
                option="remote_shallower_workers",
                default=cls._DEFAULT_REMOTE_SHALLOWER_WORKERS,
                env_vars=cls._CONFIG_ENV_VARS[
                    ("SLURM", "remote_shallower_workers")],
                value_type=int,
            ),
            remote_shallower_partition=cls._get_config_value(
                configs,
                section="SLURM",
                option="remote_shallower_partition",
                default=None,
                env_vars=cls._CONFIG_ENV_VARS[
                    ("SLURM", "remote_shallower_partition")],
                empty_is_none=True,
            ),
            remote_shallower_mem=cls._get_config_value(
                configs,
                section="SLURM",
                option="remote_shallower_mem",
                default=None,
                env_vars=cls._CONFIG_ENV_VARS[("SLURM", "remote_shallower_mem")],
                empty_is_none=True,
            ),
            remote_shallower_time=cls._get_config_value(
                configs,
                section="SLURM",
                option="remote_shallower_time",
                default=None,
                env_vars=cls._CONFIG_ENV_VARS[("SLURM", "remote_shallower_time")],
                empty_is_none=True,
            ),
        )

    @classmethod
    def from_config(cls, configfile: str = '',
                    init_slurm: bool = False,
                    config_only: bool = False) -> 'SlurmClient':
        """Creates a new SlurmClient object using the parameters read from a
        configuration file (.ini).

        Defaults paths to look for config files are:
            - /etc/slurm-config.ini
            - /OMERO/slurm-config.ini
            - ~/slurm-config.ini

        Set ``BIOMERO_SLURM_CONFIG_FILE`` to enable authoritative-file mode.
        In that mode only the configured file is read; default paths and an
        explicit ``configfile`` argument are intentionally ignored.

        Note that this is only for the SLURM-specific values that we added.
        Most configuration values are set via configuration mechanisms from
        Fabric library, like SSH settings being loaded from SSH config, 
        /etc/fabric.yml or environment variables.
        See Fabric's documentation for more info on configuration if needed.

        Args:
            configfile (str): The path to your configuration file. Optional.
            init_slurm (bool): Initiate / validate slurm setup. Optional
                Might take some time the first time with downloading, etc.

        Returns:
            SlurmClient: A new SlurmClient object.
        """
        # Load the configuration file
        # Loads from the authoritative file when configured, otherwise from
        # the default locations and given location. Missing files are okay.
        configs = cls.load_config(configfile)

        # Read the required parameters from the configuration file,
        # fallback to defaults
        ssh_settings = cls._parse_ssh_config(configs)
        slurm_data_path = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_data_path",
            default=cls._DEFAULT_SLURM_DATA_PATH,
        )
        slurm_images_path = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_images_path",
            default=cls._DEFAULT_SLURM_IMAGES_PATH,
        )
        slurm_converters_path = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_converters_path",
            default=cls._DEFAULT_SLURM_CONVERTERS_PATH,
        )
        slurm_data_bind_path = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_data_bind_path",
            default=None,
            empty_is_none=True,
        )
        shallower_settings = cls._parse_remote_shallower_config(configs)
        job_status_attempts = cls._get_config_value(
            configs,
            section="SLURM",
            option="job_status_attempts",
            default=DEFAULT_JOB_STATUS_ATTEMPTS,
            value_type=int,
        )
        job_status_retry_seconds = cls._get_config_value(
            configs,
            section="SLURM",
            option="job_status_retry_seconds",
            default=DEFAULT_JOB_STATUS_RETRY_SECONDS,
            value_type=int,
        )
        slurm_conversion_partition = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_conversion_partition",
            default=None,
            empty_is_none=True,
        )
        slurm_default_partition = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_default_partition",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[(
                "SLURM", "slurm_default_partition")],
            empty_is_none=True,
        )
        sacct_start_time = cls._get_config_value(
            configs,
            section="SLURM",
            option="sacct_start_time",
            default=cls._DEFAULT_SACCT_START_TIME,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "sacct_start_time")],
            empty_is_none=True,
        )
        sacct_days_ago = cls._get_config_value(
            configs,
            section="SLURM",
            option="sacct_days_ago",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "sacct_days_ago")],
            value_type=int,
            empty_is_none=True,
        )
        analytics_rebuild_start_time = cls._get_config_value(
            configs,
            section="ANALYTICS",
            option="analytics_rebuild_start_time",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[(
                "ANALYTICS", "analytics_rebuild_start_time")],
            empty_is_none=True,
        )
        analytics_rebuild_days_ago = cls._get_config_value(
            configs,
            section="ANALYTICS",
            option="analytics_rebuild_days_ago",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[(
                "ANALYTICS", "analytics_rebuild_days_ago")],
            value_type=int,
            empty_is_none=True,
        )

        # Processing settings: env-file submission and GPU defaults.
        env_file_submission = cls._get_config_value(
            configs,
            section="SLURM",
            option="env_file_submission",
            default=False,
            env_vars=cls._CONFIG_ENV_VARS[(
                "SLURM", "env_file_submission")],
            value_type=bool,
        )

        inject_gpu_flag = cls._get_config_value(
            configs,
            section="SLURM",
            option="inject_gpu_flag",
            default=False,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "inject_gpu_flag")],
            value_type=bool,
        )

        gpu_partition = cls._get_config_value(
            configs,
            section="SLURM",
            option="gpu_partition",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "gpu_partition")],
            empty_is_none=True,
        )

        gpu_gres = cls._get_config_value(
            configs,
            section="SLURM",
            option="gpu_gres",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "gpu_gres")],
            empty_is_none=True,
        )

        gpu_gpus = cls._get_config_value(
            configs,
            section="SLURM",
            option="gpu_gpus",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "gpu_gpus")],
            empty_is_none=True,
        )

        slurm_image_pull_via_sbatch = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_image_pull_via_sbatch",
            default=False,
            env_vars=cls._CONFIG_ENV_VARS[(
                "SLURM", "slurm_image_pull_via_sbatch")],
            value_type=bool,
        )

        image_pull_cpus = cls._get_config_value(
            configs,
            section="SLURM",
            option="image_pull_cpus",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "image_pull_cpus")],
            empty_is_none=True,
        )

        image_pull_mem = cls._get_config_value(
            configs,
            section="SLURM",
            option="image_pull_mem",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "image_pull_mem")],
            empty_is_none=True,
        )

        image_pull_time = cls._get_config_value(
            configs,
            section="SLURM",
            option="image_pull_time",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "image_pull_time")],
            empty_is_none=True,
        )

        image_pull_concurrency = cls._get_config_value(
            configs,
            section="SLURM",
            option="image_pull_concurrency",
            default=1,
            env_vars=cls._CONFIG_ENV_VARS[
                ("SLURM", "image_pull_concurrency")],
            value_type=int,
            empty_is_none=True,
        )

        image_pull_partition = cls._get_config_value(
            configs,
            section="SLURM",
            option="image_pull_partition",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[
                ("SLURM", "image_pull_partition")],
            empty_is_none=True,
        )

        apptainer_tmpdir = cls._get_config_value(
            configs,
            section="SLURM",
            option="apptainer_tmpdir",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "apptainer_tmpdir")],
            empty_is_none=True,
        )

        apptainer_cachedir = cls._get_config_value(
            configs,
            section="SLURM",
            option="apptainer_cachedir",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "apptainer_cachedir")],
            empty_is_none=True,
        )

        slurm_zip_cmd = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_zip_cmd",
            default=cls._DEFAULT_SLURM_ZIP_CMD,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "slurm_zip_cmd")],
            empty_is_none=True,
        )

        # A blank value keeps the default: the lock command is not optional.
        slurm_lock_cmd = cls._get_config_value(
            configs,
            section="SLURM",
            option="slurm_lock_cmd",
            default=cls._DEFAULT_SLURM_LOCK_CMD,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "slurm_lock_cmd")],
            empty_is_none=True,
        ) or cls._DEFAULT_SLURM_LOCK_CMD

        # Split the MODELS into paths, repos and images
        # The section may be named either [MODELS] (legacy) or [WORKFLOWS]
        # (preferred). Both are supported and merged; [MODELS] is read first so
        # [WORKFLOWS] entries take precedence on key collisions.
        models_dict = {}
        for section_name in ("MODELS", "WORKFLOWS"):
            try:
                models_dict.update(dict(configs.items(section_name)))
            except configparser.NoSectionError:
                pass
        slurm_model_paths = {}
        slurm_model_repos = {}
        slurm_model_jobs = {}
        slurm_model_jobs_params = {}
        slurm_model_use_gpu = {}
        for k, v in models_dict.items():
            suffix_repo = '_repo'
            suffix_job = '_job'
            suffix_use_gpu = '_use_gpu'
            job_param_pattern = "(.+)_job_(.+)"
            job_param_match = re.match(job_param_pattern, k)
            if k.endswith(suffix_repo):
                slurm_model_repos[k[:-len(suffix_repo)]] = v
            elif k.endswith(suffix_job):
                slurm_model_jobs[k[:-len(suffix_job)]] = v
                slurm_model_jobs_params[k[:-len(suffix_job)]] = []
            elif k.endswith(suffix_use_gpu):
                slurm_model_use_gpu[k[:-len(suffix_use_gpu)]] = (
                    str(v).lower() in TRUTHY_VALUES)
            elif job_param_match:
                slurm_model_jobs_params[job_param_match.group(1)].append(
                    f" --{job_param_match.group(2)}={v}")
            else:
                slurm_model_paths[k] = v
        logger.info(f"Using job params: {slurm_model_jobs_params}")

        # Parse global sbatch params from [SLURM] section (sbatch_<key>=<value>).
        # These are applied as a fallback to all workflow submissions; per-workflow
        # job params always take precedence.
        slurm_global_job_params = []
        try:
            slurm_items = dict(configs.items("SLURM"))
            for k, v in slurm_items.items():
                if k.startswith("sbatch_") and v:
                    param_name = k[len("sbatch_"):]
                    slurm_global_job_params.append(f" --{param_name}={v}")
        except configparser.NoSectionError:
            pass
        if slurm_global_job_params:
            logger.info(f"Using global sbatch params: {slurm_global_job_params}")

        slurm_script_path = configs.get(
            "SLURM", "slurm_script_path",
            fallback=cls._DEFAULT_SLURM_GIT_SCRIPT_PATH)
        slurm_script_repo = configs.get(
            "SLURM", "slurm_script_repo",
            fallback=None
        )

        # Parse converters, if available
        try:
            converter_items = configs.items("CONVERTERS")
            if converter_items:
                converter_images = dict(converter_items)
            else:
                converter_images = None  # Section exists but is empty
        except configparser.NoSectionError:
            converter_images = None  # Section does not exist

        # Analytics settings: a missing section or option leaves them on.
        analytics_flags = {
            option: cls._get_config_value(
                configs, section="ANALYTICS", option=option, default=True,
                value_type=bool)
            for option in ("track_workflows", "enable_job_accounting",
                           "enable_job_progress", "enable_workflow_analytics")}
        track_workflows = analytics_flags["track_workflows"]
        enable_job_accounting = analytics_flags["enable_job_accounting"]
        enable_job_progress = analytics_flags["enable_job_progress"]
        enable_workflow_analytics = analytics_flags["enable_workflow_analytics"]
        # Resolved here: the SQLALCHEMY_URL environment variable wins over the
        # ini value, and also works without an ANALYTICS section.
        sqlalchemy_url = cls._get_config_value(
            configs,
            section='ANALYTICS',
            option='sqlalchemy_url',
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[('ANALYTICS', 'sqlalchemy_url')],
        )

        # Create the SlurmClient object with the parameters read from
        # the config file
        return cls(host=ssh_settings.host,
                   ssh_recovery_timeout=ssh_settings.ssh_recovery_timeout,
                   slurm_lock_cmd=slurm_lock_cmd,
                   inline_ssh_env=ssh_settings.inline_ssh_env,
                   slurm_data_path=slurm_data_path,
                   slurm_images_path=slurm_images_path,
                   slurm_converters_path=slurm_converters_path,
                   slurm_model_paths=slurm_model_paths,
                   slurm_model_repos=slurm_model_repos,
                   slurm_model_images=None,
                   converter_images=converter_images,
                   slurm_model_jobs=slurm_model_jobs,
                   slurm_model_jobs_params=slurm_model_jobs_params,
                   slurm_model_use_gpu=slurm_model_use_gpu,
                   slurm_script_path=slurm_script_path,
                   slurm_script_repo=slurm_script_repo,
                   init_slurm=init_slurm,
                   # Pass analytics settings to the constructor
                   track_workflows=track_workflows,
                   enable_job_accounting=enable_job_accounting,
                   enable_job_progress=enable_job_progress,
                   enable_workflow_analytics=enable_workflow_analytics,
                   sqlalchemy_url=sqlalchemy_url,
                   config_only=config_only,
                   slurm_data_bind_path=slurm_data_bind_path,
                   remote_shallow_zarr=shallower_settings.remote_shallow_zarr,
                   remote_shallower_workers=(
                       shallower_settings.remote_shallower_workers),
                   remote_shallower_partition=(
                       shallower_settings.remote_shallower_partition),
                   remote_shallower_mem=shallower_settings.remote_shallower_mem,
                   remote_shallower_time=(
                       shallower_settings.remote_shallower_time),
                   job_status_attempts=job_status_attempts,
                   job_status_retry_seconds=job_status_retry_seconds,
                   slurm_conversion_partition=slurm_conversion_partition,
                   slurm_default_partition=slurm_default_partition,
                   sacct_start_time=sacct_start_time,
                   sacct_days_ago=sacct_days_ago,
                   env_file_submission=env_file_submission,
                   inject_gpu_flag=inject_gpu_flag,
                   gpu_partition=gpu_partition,
                   gpu_gres=gpu_gres,
                   gpu_gpus=gpu_gpus,
                   slurm_global_job_params=slurm_global_job_params,
                   slurm_image_pull_via_sbatch=slurm_image_pull_via_sbatch,
                   image_pull_cpus=image_pull_cpus,
                   image_pull_mem=image_pull_mem,
                   image_pull_time=image_pull_time,
                   image_pull_concurrency=image_pull_concurrency,
                   image_pull_partition=image_pull_partition,
                   apptainer_tmpdir=apptainer_tmpdir,
                   apptainer_cachedir=apptainer_cachedir,
                   slurm_zip_cmd=slurm_zip_cmd,
                   analytics_rebuild_start_time=analytics_rebuild_start_time,
                   analytics_rebuild_days_ago=analytics_rebuild_days_ago)

    def cleanup_tmp_files(self,
                          slurm_job_id: str,
                          filename: str = None,
                          data_location: str = None,
                          logfile: str = None,
                          ) -> Result:
        """
        Cleanup zip and unzipped files/folders associated with a Slurm job.

        Args:
            slurm_job_id (str): The job ID of the Slurm script.
            filename (str): The zip filename on Slurm.
            data_location (str, optional): The location of data files on Slurm.
                If not provided, it will be extracted from the log file.
            logfile (str, optional): The log file of the Slurm job. 
                If not provided, a default log file will be used.

        Returns:
            Result: The result of the cleanup operation.

        Note:
            The cleanup process involves removing the specified zip file, 
            the log file, and associated data files and folders.

        Example:
            # Cleanup temporary files for a Slurm job
            client.cleanup_tmp_files("12345", "output.zip")
        """
        cmds = []
        # zip
        if filename:
            rmzip = f"rm \"{filename}\".*"
            cmds.append(rmzip)
        # log
        if logfile is None:
            logfile = self._LOGFILE
            logfile = logfile.format(slurm_job_id=slurm_job_id)
        # -f so cleanup never errors when a job wrote to a different log
        # convention (e.g. a conversion array job writes omero-<id>_*.log
        # rather than the single omero-<id>.log).
        rmlog = f"rm -f \"{logfile}\""
        cmds.append(rmlog)
        # converter logs
        clog = self._CONVERTER_LOGFILE
        clog = clog.format(slurm_job_id=slurm_job_id)
        rmclog = f"rm -f {clog}"
        cmds.append(rmclog)

        # data
        if data_location is None:
            data_location = self.extract_data_location_from_log(logfile)

        if data_location:
            rmdata = f"rm -rf \"{data_location}\" \"{data_location}\".*"
            cmds.append(rmdata)

            # convert config file
            config_file = f"config_{os.path.basename(data_location)}.txt"
            rmconfig = f"rm \"{config_file}\""
            cmds.append(rmconfig)
        else:
            logger.warning(
                f"Could not extract data location from log {logfile}. Skipping cleanup.")

        try:
            # do as much as possible, not conditional removal
            result = self.run_commands(cmds, sep=' ; ')
        except UnexpectedExit as e:
            logger.warning(e)
            result = e.result
        return result or None

    def validate(self, validate_slurm_setup: bool = False):
        """Validate the connection to the Slurm cluster by running
        a simple command.

        Args:
            validate_slurm_setup (bool): Whether to also check
                and fix the Slurm setup (folders, images, etc.)

        Returns:
            bool:
                True if the validation is successful,
                False otherwise.
        """
        connected = self.run_read_only(self._ECHO_CMD).ok
        if connected and validate_slurm_setup:
            try:
                self.setup_slurm()
            except SSHException as e:
                logger.error(e)
                return False
        return connected

    def get_queue_load(self) -> "QueueLoad":
        """Report how busy the CPU and GPU partitions of the cluster are.

        The CPU partition is ``slurm_default_partition``, or the scheduler's
        default partition when that is unset. The GPU partition is
        ``gpu_partition``; without one, GPU jobs share a partition with CPU
        jobs and have no queue of their own to report. Generic resources
        (such as GPUs) are counted on the nodes of the GPU partition, or of
        the CPU partition without one. Per-workflow partition overrides are
        not considered. Runs sinfo and squeue in one read-only SSH call of
        fixed commands, which count on the cluster so the output stays small.

        Returns:
            QueueLoad: The load per partition, and the generic resources.

        Raises:
            SSHException: If squeue failed. When only sinfo fails, no
                partition or resource is known.
        """
        partition_output, node_output, pending_output = (
            self.run_commands_split_out(
                [self._PARTITION_LOAD_CMD, self._NODE_GRES_CMD,
                 self._PENDING_JOBS_CMD],
                read_only=True, log_stdout=False))
        pending_jobs = self._count_waiting_jobs(pending_output)
        loads, scheduler_default = self._parse_partition_load(
            partition_output, pending_jobs)
        cpu_partition = self.slurm_default_partition or scheduler_default
        gres_partition = self.gpu_partition or cpu_partition
        logger.debug(
            f"Queue load: CPU partition {cpu_partition!r}, "
            f"GPU partition {self.gpu_partition!r}, "
            f"resources counted in {gres_partition!r}")
        return QueueLoad(
            cpu=self._partition_load_of(cpu_partition, loads),
            gpu=self._partition_load_of(self.gpu_partition, loads),
            gres=self._count_gres(node_output, gres_partition,
                                  self._requested_gres()))

    @classmethod
    def _count_waiting_jobs(cls, pending_output: str) -> Dict[str, int]:
        """Count the jobs that wait for resources or priority, per partition.

        Pending jobs that wait for anything else (held, a dependency, a begin
        time) are not a traffic jam and are not counted.

        Args:
            pending_output (str): Output of ``_PENDING_JOBS_CMD``: lines of
                ``<count> <partitions>|<reason>``, and the done mark.

        Returns:
            Dict[str, int]: Waiting jobs per partition name.

        Raises:
            SSHException: If squeue did not complete (no done mark).
        """
        waiting_jobs = {}
        squeue_completed = False
        for line in pending_output.splitlines():
            count, _, partitions_and_reason = line.strip().partition(" ")
            if partitions_and_reason == cls._SQUEUE_DONE_MARK:
                squeue_completed = True
                continue
            partitions, _, reason = partitions_and_reason.rpartition("|")
            if not count.isdigit() or reason not in cls._WAITING_REASONS:
                continue
            for partition in partitions.split(","):
                waiting_jobs[partition] = (
                    waiting_jobs.get(partition, 0) + int(count))
        if not squeue_completed:
            raise SSHException(
                f"squeue did not report the pending jobs: {pending_output!r}")
        return waiting_jobs

    @classmethod
    def _parse_partition_load(
            cls, partition_output: str, pending_jobs: Dict[str, int]
    ) -> Tuple[Dict[str, PartitionLoad], Optional[str]]:
        """Parse sinfo partition lines into loads and the default partition.

        Args:
            partition_output (str): Output of ``_PARTITION_LOAD_CMD``.
            pending_jobs (Dict[str, int]): Waiting jobs per partition.

        Returns:
            Tuple[Dict[str, PartitionLoad], Optional[str]]: The load per
                partition name, and the scheduler's default partition.
        """
        loads = {}
        scheduler_default = None
        for line in partition_output.split():
            fields = line.split("|")
            try:
                name, state, nodes, cpus = fields
                _, nodes_idle, _, nodes_total = map(int, nodes.split("/"))
                _, cpus_idle, _, cpus_total = map(int, cpus.split("/"))
            except ValueError:
                logger.warning(f"Ignoring malformed sinfo line: {line}")
                continue
            if name.endswith(cls._DEFAULT_PARTITION_MARK):
                name = name[:-len(cls._DEFAULT_PARTITION_MARK)]
                scheduler_default = name
            loads[name] = PartitionLoad(
                partition=name,
                available=state == cls._PARTITION_UP,
                nodes_idle=nodes_idle,
                nodes_total=nodes_total,
                cpus_idle=cpus_idle,
                cpus_total=cpus_total,
                pending_jobs=pending_jobs.get(name, 0))
        return loads, scheduler_default

    @staticmethod
    def _partition_load_of(partition: Optional[str],
                           loads: Dict[str, PartitionLoad]
                           ) -> Optional[PartitionLoad]:
        """Return the load of a partition, or None if it is unset or unknown."""
        if not partition:
            return None
        if partition not in loads:
            logger.warning(
                f"Partition {partition!r} is not known to the cluster; "
                "its queue load is not reported")
            return None
        return loads[partition]

    @classmethod
    def _count_gres(cls, node_output: str, partition: Optional[str],
                    requested: List[Tuple[str, Optional[str]]]
                    ) -> List["GresLoad"]:
        """Count free and total generic resources per type in a partition.

        Units count as free only on nodes that accept jobs and have CPUs left
        (idle or mixed); a fully allocated, down or drained node has none.

        Args:
            node_output (str): Output of ``_NODE_GRES_CMD``.
            partition (Optional[str]): The partition whose nodes count.
            requested (List[Tuple[str, Optional[str]]]): The resources BIOMERO
                requests, as (name, type or None for any type).

        Returns:
            List[GresLoad]: One entry per resource type, sorted by name.
        """
        totals, used_counts = {}, {}
        for line in node_output.splitlines():
            fields = [field.strip() for field in line.split("|")]
            if len(fields) < 5:
                continue
            _, node_partition, gres, gres_used, state = fields[:5]
            if node_partition.rstrip(cls._DEFAULT_PARTITION_MARK) != partition:
                continue
            node_accepts_jobs = (state.rstrip(cls._NODE_STATE_FLAGS)
                                 in cls._NODE_STATES_WITH_ROOM)
            node_used = cls._parse_gres(gres_used)
            for gres_type, count in cls._parse_gres(gres).items():
                # A node without room for a job has no free units either.
                units_in_use = (node_used.get(gres_type, 0)
                                if node_accepts_jobs else count)
                totals[gres_type] = totals.get(gres_type, 0) + count
                used_counts[gres_type] = (used_counts.get(gres_type, 0)
                                          + units_in_use)
        return [GresLoad(gres=gres_type,
                         free=totals[gres_type] - used_counts[gres_type],
                         total=totals[gres_type],
                         requested=cls._gres_is_requested(gres_type,
                                                          requested))
                for gres_type in sorted(totals)]

    @classmethod
    def _parse_gres(cls, gres_field: str) -> Dict[str, int]:
        """Parse a sinfo gres field into units per ``name[:type]``.

        Args:
            gres_field (str): For example ``gpu:a100:4(S:0-1),gpu:v100:2``.

        Returns:
            Dict[str, int]: For example ``{"gpu:a100": 4, "gpu:v100": 2}``.
        """
        counts = {}
        # Drop the socket and index details such as ``(S:0-1)`` first: they
        # may contain commas themselves. ``(null)`` stays: some Slurm versions
        # write an untyped gres in use as ``gpu:(null):0``.
        without_details = re.sub(r"\([^()]*:[^()]*\)", "", gres_field)
        for entry in without_details.split(","):
            match = cls._GRES_ENTRY.match(entry.strip())
            if not match:
                continue
            node_type = (None if match["type"] == cls._SLURM_NULL
                         else match["type"])
            gres_type = ":".join(
                part for part in (match["name"], node_type) if part)
            counts[gres_type] = counts.get(gres_type, 0) + int(match["count"])
        return counts

    def _requested_gres(self) -> List[Tuple[str, Optional[str]]]:
        """Return the generic resources the GPU settings and workflows request.

        Reads ``gpu_gres``, ``gpu_gpus``, the global ``sbatch_`` parameters
        and each workflow's job parameters (``--gres`` and ``--gpus``).

        Returns:
            List[Tuple[str, Optional[str]]]: (name, type or None for any).
        """
        gres_requests = [self.gpu_gres] if self.gpu_gres else []
        gpus_requests = [self.gpu_gpus] if self.gpu_gpus else []
        job_params = list(self.slurm_global_job_params)
        for params in (self.slurm_model_jobs_params or {}).values():
            job_params.extend(params)
        for param in job_params:
            flag, _, value = param.strip().partition("=")
            if flag == "--gres":
                gres_requests.append(value)
            elif flag == "--gpus":
                gpus_requests.append(value)
        requested = []
        for request in gres_requests:
            for entry in request.split(","):
                name, _, gres_type = self._strip_gres_count(
                    entry.strip().removeprefix("gres/")).partition(":")
                requested.append((name, gres_type or None))
        for request in gpus_requests:
            for entry in request.split(","):
                requested.append(
                    (self._GPU_GRES_NAME,
                     self._strip_gres_count(entry.strip()) or None))
        return requested

    @staticmethod
    def _strip_gres_count(request: str) -> str:
        """Drop the unit count from a resource request (``gpu:a100:2``)."""
        return re.sub(r"(^|:)\d+$", "", request)

    @staticmethod
    def _gres_is_requested(gres_type: str,
                           requested: List[Tuple[str, Optional[str]]]
                           ) -> bool:
        """Whether a request can use a resource type (``gpu:a100``).

        A request without a type can use every type of its name; a request
        with a type cannot use units the cluster lists without one.
        """
        name, _, node_type = gres_type.partition(":")
        return any(requested_name == name
                   and (requested_type is None or requested_type == node_type)
                   for requested_name, requested_type in requested)

    @classmethod
    def read_cluster_status_settings(
            cls, configfile: str = '') -> ClusterStatusSettings:
        """Read the cluster status settings from the configuration.

        Cheap enough to call on every round of a polling loop, so changes in
        the admin interface apply without a restart.

        Args:
            configfile (str): An extra configuration file; see
                ``load_config``.

        Returns:
            ClusterStatusSettings: The parsed settings.
        """
        return cls._parse_cluster_status_config(cls.load_config(configfile))

    @classmethod
    def _parse_cluster_status_config(
            cls, configs: configparser.ConfigParser) -> ClusterStatusSettings:
        """Parse the cluster status settings from ``[SLURM]``.

        An empty, missing or zero interval turns the checks off. Each option
        can be overridden by its environment variable.

        Args:
            configs (configparser.ConfigParser): The loaded configuration.

        Returns:
            ClusterStatusSettings: The parsed settings.
        """
        interval_seconds = cls._get_config_value(
            configs,
            section="SLURM",
            option="cluster_status_interval",
            default=None,
            env_vars=cls._CONFIG_ENV_VARS[("SLURM", "cluster_status_interval")],
            value_type=int,
            empty_is_none=True,
        )
        retention_days = cls._get_config_value(
            configs,
            section="SLURM",
            option="cluster_status_retention_days",
            default=CLUSTER_STATUS_RETENTION_DAYS_DEFAULT,
            env_vars=cls._CONFIG_ENV_VARS[
                ("SLURM", "cluster_status_retention_days")],
            value_type=int,
            empty_is_none=True,
        )
        return ClusterStatusSettings(
            interval_seconds=(interval_seconds
                              if interval_seconds and interval_seconds > 0
                              else None),
            retention_days=max(retention_days, 0))

    def refresh_cluster_status_if_due(
            self, settings: ClusterStatusSettings) -> bool:
        """Check the cluster and store the result, if a check is due.

        A check is due when nothing is stored, the stored status is one
        interval old, or a reader requested a refresh after it. The status is
        stored in the tracking database (``sqlalchemy_url``), with its history
        (see ``biomero.database.store_cluster_status``). Works on a
        config-only client too, which a long-running caller should use: it
        is created without contacting the cluster, so an outage is stored as
        such at the first check.

        Args:
            settings (ClusterStatusSettings): The cluster status settings,
                from ``read_cluster_status_settings``.

        Returns:
            bool: True when the cluster was checked and the result stored.

        Raises:
            ValueError: If no tracking database is configured.
        """
        if not settings.interval_seconds:
            logger.debug("Cluster status checks are off "
                         "(no cluster_status_interval)")
            return False
        if not self.sqlalchemy_url:
            raise ValueError("Storing the cluster status needs the tracking "
                             "database: set sqlalchemy_url or SQLALCHEMY_URL")
        # Registers this client as a user of the engine (once; released when
        # its ``with`` block ends), creating any missing tables.
        EngineManager.acquire(self._engine_token,
                              sqlalchemy_url=self.sqlalchemy_url)
        session = EngineManager.get_session()
        try:
            stored_status = read_cluster_status(session)
            # End the read transaction: no connection may sit idle in a
            # transaction during the SSH check or between rounds.
            session.rollback()
            if not cluster_status_is_due(stored_status,
                                         settings.interval_seconds):
                logger.debug("Cluster status is recent; no check due")
                return False
            status = self.check_cluster_status()
            store_cluster_status(session, status, settings.retention_days)
        except DBAPIError:
            # A failed statement leaves this thread's session unusable until
            # it is rolled back; the caller logs the error and retries.
            session.rollback()
            raise
        self._log_cluster_status(stored_status, status)
        return True

    def check_cluster_status(self) -> ClusterStatus:
        """Check whether the cluster answers, its workflows and its queues.

        Never raises for the cluster: an unreachable cluster is reported as
        such, and versions or queue load that cannot be read are left empty,
        with a warning.

        Returns:
            ClusterStatus: The result, timed at the start of the check.
        """
        checked_at = datetime.now(timezone.utc)
        if not self._cluster_answers():
            return ClusterStatus(reachable=False, checked_at=checked_at,
                                 workflow_versions={}, queue_load=None)
        try:
            workflow_versions, _ = self.get_all_image_versions_and_data_files()
        except Exception as error:
            logger.warning(f"Could not list the installed workflow versions: "
                           f"{error}")
            workflow_versions = {}
        try:
            queue_load_dict = self.get_queue_load().as_dict()
        except Exception as error:
            logger.warning(f"Could not read the queue load: {error}")
            queue_load_dict = None
        return ClusterStatus(reachable=True, checked_at=checked_at,
                             workflow_versions=workflow_versions,
                             queue_load=queue_load_dict)

    def _cluster_answers(self) -> bool:
        """Run a trivial command once, without waiting for SSH to recover.

        ``validate()`` would retry for the whole SSH recovery window, so an
        unreachable cluster would only be reported after many minutes.
        """
        try:
            return self.run(self._ECHO_CMD, hide=True, warn=True).ok
        except Exception as error:
            # Repeats every interval during an outage: the change to
            # unreachable is logged at WARNING by ``_log_cluster_status``.
            logger.debug(f"The Slurm cluster does not answer: {error}")
            return False

    @staticmethod
    def _log_cluster_status(previous: Optional[ClusterStatus],
                            status: ClusterStatus) -> None:
        """Log a check: WARNING when the cluster became unreachable, INFO when
        it became reachable or the check was asked for, else DEBUG."""
        reachability = "reachable" if status.reachable else "not reachable"
        changed = previous is None or previous.reachable != status.reachable
        requested = bool(previous and previous.refresh_requested_at
                         and previous.refresh_requested_at
                         > previous.checked_at)
        if changed and not status.reachable:
            level = logging.WARNING
        elif changed or requested:
            level = logging.INFO
        else:
            level = logging.DEBUG
        logger.log(level, f"Checked the Slurm cluster: {reachability}, "
                          f"{len(status.workflow_versions)} workflows, queue "
                          f"load {'read' if status.queue_load else 'unknown'}"
                          f"{' (requested)' if requested else ''}")

    def get_recent_log_command(self, log_file: str, n: int = 10) -> str:
        """
        Get the command to retrieve the recent log entries from a
        specified log file.

        Args:
            log_file (str): The path to the log file.
            n (int, optional): The number of recent log entries to retrieve.
                Defaults to 10.

        Returns:
            str: The command to retrieve the recent log entries.
        """
        return self._TAIL_LOG_CMD.format(n=n, log_file=log_file)

    def get_active_job_progress(self,
                                slurm_job_id: str,
                                pattern: str = r"\d+%",
                                env: Optional[Dict[str, str]] = None) -> Any:
        """
        Get the progress of an active Slurm job from its logfiles.

        Args:
            slurm_job_id (str): The ID of the Slurm job.
            pattern (str): The pattern to match in the job log to extract
                the progress (default: r"\\d+%").

            env (Dict[str, str], optional): Optional environment variables 
                to set when running the command. Defaults to None.

        Returns:
            Any: The progress of the Slurm job according to the pattern, or None.
        """
        cmdlist = []
        cmd = self.get_recent_log_command(
            log_file=self._LOGFILE.format(slurm_job_id=slurm_job_id))
        cmdlist.append(cmd)
        if env is None:
            env = {}
        try:
            result = self.run_commands_read_only(cmdlist, env=env)
        except (ssh_recovery.SSHRecoveryTimeout,
                ssh_recovery.SSHRecoveryCancelled):
            # Optional progress must not suppress the recovery stop policy.
            raise
        except Exception as e:
            logger.error(f"Issue with run command: {e}")
            return None
        # Match the specified pattern in the result's stdout
        latest_progress = None
        try:
            latest_progress = re.findall(
                pattern, result.stdout)[-1]
        except Exception as e:
            logger.warning(f"Issue with extracting progress: {e}")

        return latest_progress

    def _set_connection_stage_timeouts(self) -> None:
        """Bound the connection stages so that a silent stall is detected.

        Defaults only: a stricter value that the caller or the SSH
        configuration sets stays in force. The caller's ``connect_kwargs``
        is copied first, as it may be shared with other connections.
        """
        self.connect_timeout = (
            self.connect_timeout or SSH_CONNECT_TIMEOUT_SECONDS)
        self.connect_kwargs = dict(self.connect_kwargs)
        self.connect_kwargs.setdefault(
            "banner_timeout", SSH_BANNER_TIMEOUT_SECONDS)
        self.connect_kwargs.setdefault(
            "auth_timeout", SSH_AUTH_TIMEOUT_SECONDS)

    def _enable_tcp_keepalive(self) -> None:
        """Make a quiet SSH link detectable without limiting long commands.

        Sets the SSH keepalive and, where the platform has them, the TCP
        keepalive options. The values are in ``biomero.constants``.
        """
        self.transport.set_keepalive(SSH_KEEPALIVE_SECONDS)
        sock = self.transport.sock
        if not isinstance(sock, socket.socket):
            logger.debug("No TCP socket to set keepalive on")
            return
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        tcp_options = {
            "TCP_KEEPIDLE": TCP_KEEPALIVE_IDLE_SECONDS,
            "TCP_KEEPINTVL": TCP_KEEPALIVE_INTERVAL_SECONDS,
            "TCP_KEEPCNT": TCP_KEEPALIVE_PROBES,
            "TCP_USER_TIMEOUT": TCP_USER_TIMEOUT_MILLISECONDS,
        }
        for name, value in tcp_options.items():
            option = getattr(socket, name, None)
            if option is None:
                logger.debug(f"TCP keepalive {name} not on this platform")
                continue
            try:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
            except OSError as error:
                logger.debug(f"TCP keepalive {name} unavailable: {error}")

    def open(self):
        """Open the SSH connection and make a quiet link detectable."""
        result = super().open()
        ssh_recovery.limit_channel_open(self)
        if self.ssh_recovery_timeout and self.transport is not None:
            self._enable_tcp_keepalive()
        return result

    @ssh_recovery.read_only
    def run_read_only(self, command, **kwargs):
        """Bound, reconnect and repeat a caller-declared short read."""
        return self.run(command, **kwargs)

    @ssh_recovery.read_only
    def run_commands_read_only(self, commands, env=None, **kwargs):
        """Read remote state while preserving the last known job status."""
        return self.run_commands(commands, env=env, **kwargs)

    def run_commands(self, cmdlist: List[str],
                     env: Optional[Dict[str, str]] = None,
                     sep: str = ' && ',
                     log_stdout: bool = True,
                     log_level: int = logging.INFO,
                     **kwargs) -> Result:
        """
        Run a list of shell commands consecutively on the Slurm cluster,
        ensuring the success of each before proceeding to the next.

        The environment variables can be set using the `env` argument.
        These commands retain the same session (environment variables
        etc.), unlike running them separately.

        Args:
            cmdlist (List[str]): A list of shell commands to run on Slurm.
            env (Dict[str, str], optional): Optional environment variables to
                set when running the command. Defaults to None.
            sep (str, optional): The separator used to concatenate the 
                commands. Defaults to ' && '.
            log_stdout (bool, optional): Whether to log the stdout output.
                Defaults to True.
            log_level (int, optional): Log level of the command line, for
                long generated scripts. Defaults to INFO.
            **kwargs: Additional keyword arguments.

        Returns:
            Result: The result of the last command in the list.
        """
        if env is None:
            env = {}
        cmd = sep.join(cmdlist)
        logger.log(
            log_level,
            f"Running commands, with env {env} and sep {sep} \
                and {kwargs}: {cmd}")
        result = self.run(cmd, env=env, **kwargs)  # out_stream=out_stream,

        if log_stdout:
            try:
                # Watch out for UnicodeEncodeError when you str() this.
                logger.info(f"{result.stdout}")
            except UnicodeEncodeError as e:
                logger.error(f"Unicode error: {e}")
                # TODO: ONLY stdout RECODE NEEDED?? or also error?
                result.stdout = result.stdout.encode(
                    'utf-8', 'ignore').decode('utf-8')
        return result

    def str_to_class(self, module_name: str, class_name: str, *args, **kwargs):
        """
        Return a class instance from a string reference.

        Args:
            module_name (str): The name of the module.
            class_name (str): The name of the class.
            *args: Additional positional arguments for the class constructor.
            **kwargs: Additional keyword arguments for the class constructor.

        Returns:
            object: An instance of the specified class, or None if the class or
                module does not exist.
        """
        class_ = None
        try:
            module_ = importlib.import_module(module_name)
            try:
                class_ = getattr(module_, class_name)(*args, **kwargs)
            except AttributeError:
                logger.error('Class does not exist')
        except ImportError:
            logger.error('Module does not exist')
        return class_ or None

    def run_commands_split_out(self,
                               cmdlist: List[str],
                               env: Optional[Dict[str, str]] = None,
                               read_only: bool = False,
                               log_stdout: bool = True
                               ) -> List[str]:
        """Run a list of shell commands consecutively and split the output
        of each command.

        Each command in the list is executed with a separator in between
        that is unique and can be used to split
        the output of each command later. The separator used is specified
        by the `_OUT_SEP` attribute of the
        SlurmClient instance.

        Args:
            cmdlist (List[str]): A list of shell commands to run.
            env (Dict[str, str], optional): Optional environment variables 
                to set when running the command. Defaults to None.
            read_only (bool, optional): Whether the commands only read
                remote state, so an interrupted SSH call may be repeated
                (``run_commands_read_only``). Defaults to False.
            log_stdout (bool, optional): Whether to log the output.
                Defaults to True.

        Returns:
            List[str]:
                A list of strings, where each string corresponds to
                the output of a single command in `cmdlist` split
                by the separator `_OUT_SEP`.

        Raises:
            SSHException: If any of the commands fail to execute successfully.
        """
        run = self.run_commands_read_only if read_only else self.run_commands
        try:
            result = run(cmdlist, env=env, sep=f" ; echo {self._OUT_SEP} ; ",
                         log_stdout=log_stdout)
        except UnexpectedExit as e:
            logger.warning(e)
            result = e.result
        if result.ok:
            response = result.stdout
            split_responses = response.split(self._OUT_SEP)
            return split_responses
        else:
            # If the result is not ok, log the error and raise an SSHException
            error = f"Result is not ok: {result}"
            logger.error(error)
            raise SSHException(error)

    def list_active_jobs(self,
                         env: Optional[Dict[str, str]] = None) -> List[str]:
        """
        Get a list of active jobs from SLURM.

        Args:
            env (Dict[str, str], optional): Optional environment variables to 
                set when running the command. Defaults to None.

        Returns:
            List[str]: A list of job IDs.
        """
        # cmd = self._ACTIVE_JOBS_CMD
        cmd = self.get_jobs_info_command(start_time="now", states="r")
        logger.info("Retrieving list of active jobs from Slurm")
        result = self.run_commands([cmd], env=env)
        job_list = result.stdout.strip().split('\n')
        job_list.reverse()
        return job_list

    def list_completed_jobs(self,
                            env: Optional[Dict[str, str]] = None) -> List[str]:
        """
        Get a list of completed jobs from SLURM.

        Args:
            env (Dict[str, str], optional): Optional environment variables to
                set when running the command. Defaults to None.

        Returns:
            List[str]: A list of job IDs.
        """

        cmd = self.get_jobs_info_command(states="cd")
        logger.info("Retrieving a list of completed jobs from Slurm")
        result = self.run_commands([cmd], env=env, log_stdout=False)
        job_list = [job.strip() for job in result.stdout.strip().split('\n')]
        job_list.reverse()
        logger.info(
            f"Found {len(job_list)} completed jobs: {job_list[:5]}{'...' if len(job_list) > 5 else ''}")
        return job_list

    def list_all_jobs(self, env: Optional[Dict[str, str]] = None) -> List[str]:
        """
        Get a list of all jobs from SLURM.

        Args:
            env (Dict[str, str], optional): Optional environment variables 
                to set when running the command. Defaults to None.

        Returns:
            List[str]: A list of job IDs.
        """

        cmd = self.get_jobs_info_command()
        logger.info("Retrieving a list of all jobs from Slurm")
        result = self.run_commands([cmd], env=env, log_stdout=False)
        job_list = result.stdout.strip().split('\n')
        job_list.reverse()
        logger.info(
            f"Found {len(job_list)} total jobs: {job_list[:5]}{'...' if len(job_list) > 5 else ''}")
        return job_list

    def get_jobs_info_command(self, start_time: str = None,
                              end_time: str = "now",
                              columns: str = "JobId",
                              states: str = "r,cd,f,to,rs,dl,nf") -> str:
        """Return the Slurm command to retrieve information about old jobs.

        The command will be formatted with the specified start time, which is
        expected to be in the ISO format "YYYY-MM-DD".
        The command will use the "sacct" tool to query the
        Slurm accounting database for jobs that started on or after the
        specified start time, and will output only the job IDs (-o JobId)
        without header or trailer lines (-n -X).

        Args:
            start_time (str): The start time from which to retrieve job
                information. Defaults to None, which resolves in priority order:
                class default (2023-01-01), then ``sacct_start_time`` config,
                then ``sacct_days_ago`` config (relative), then env var
                ``BIOMERO_SACCT_START_TIME``, then env var
                ``BIOMERO_SACCT_START_DAYS_AGO`` (relative, highest priority).
            end_time (str): The end time until which to retrieve job
                information. Defaults to "now".
            columns (str): The columns to retrieve from the job information.
                Defaults to "JobId". It is comma separated, e.g. "JobId,State".
            states (str): The job states to include in the query.
                Defaults to "r,cd,f,to,rs,dl,nf".

        Returns:
            str:
                A string representing the Slurm command to retrieve
                information about old jobs.
        """
        if start_time is None:
            # Priority (low to high):
            # 1. class default  -> "2023-01-01" (backward compatible)
            # 2. resolved instance sacct_start_time (config/env absolute)
            # 3. resolved instance sacct_days_ago (config/env relative, highest)
            start_time = self.sacct_start_time
            if self.sacct_days_ago is not None:
                start_time = (
                    datetime.now() - timedelta(days=int(self.sacct_days_ago))
                ).strftime("%Y-%m-%d")
        return self._ALL_JOBS_CMD.format(start_time=start_time,
                                         end_time=end_time,
                                         states=states,
                                         columns=columns)

    def transfer_data(self, local_path: str) -> Result:
        """
        Transfers a file or directory from the local machine to the remote
        Slurm cluster.

        Args:
            local_path (str): The local path to the file or directory to
                transfer.

        Returns:
            Result: The result of the file transfer operation.
        """
        logger.info(
            f"Transfering file {local_path} to {self.slurm_data_path}")
        remote_path = posixpath.join(
            self.slurm_data_path, os.path.basename(local_path))
        return ssh_recovery.atomic_put(self, local_path, remote_path)

    def unpack_data(self, zipfile: str,
                    env: Optional[Dict[str, str]] = None) -> Result:
        """
        Unpacks a zipped file on the remote Slurm cluster.

        Args:
            zipfile (str): The name of the zipped file to be unpacked.

            env (Dict[str, str], optional): Optional environment variables 
                to set when running the command. Defaults to None.

        Returns:
            Result: The result of the command.

        Raises:
            UnexpectedExit: If the extraction failed or left no usable image
                input (see ``get_input_validation_command``).
        """
        unzip_cmd = self.get_unzip_command(zipfile)
        input_validation_cmd = self.get_input_validation_command(zipfile)
        logger.info(f"Unpacking {zipfile} on Slurm")
        zip_file = posixpath.join(self.slurm_data_path, f"{zipfile}.zip")
        unpacked_marker = posixpath.join(
            self.slurm_data_path, f"{zipfile}{UNPACKED_MARKER_SUFFIX}")
        # Extract once: a repeated request after a lost connection must not
        # race the extraction that may still run. A zip uploaded again
        # (newer than the marker) is extracted again. Archive tools can
        # succeed although their filters matched nothing, so the extraction
        # counts as done only when the input check passes: a failed check
        # writes no marker, and a repeated request extracts again.
        unpack_script = remote_scripts.run_once_script(
            f"({unzip_cmd}) && ({input_validation_cmd})", unpacked_marker,
            stale_if_newer=[zip_file],
            reuse_message="Input already extracted")
        return self._run_locked(
            unpack_script, f"{unpacked_marker}.lock",
            f"extract {zipfile}", env=env)

    def get_input_validation_command(self, zipfile: str) -> str:
        """Build a check that extraction left a usable image input.

        Archive tools can exit 0 although their member filters matched
        nothing, so ``unpack_data`` runs this check after extraction and a
        workflow never starts on an empty input folder. An input is usable
        when the top level of ``data/in`` (the top level of the archive)
        holds a nonempty TIFF, or a Zarr directory with root metadata
        (``zarr.json`` for Zarr v3; ``.zgroup`` and ``.zattrs`` for Zarr v2).
        The names come from ``ZARR_INPUT_PATTERNS`` and
        ``TIFF_INPUT_PATTERNS``, which also make up the default extraction
        filter.

        Args:
            zipfile (str): The name of the extracted archive, without
                extension, as given to ``unpack_data``.

        Returns:
            str: A shell script that exits 0 at the first usable input and
                otherwise prints an error and exits 1.
        """
        input_dir = shlex.quote(
            posixpath.join(self.slurm_data_path, zipfile, "data", "in"))
        zarr_inputs = " ".join(
            f'"$input_dir"/{pattern}' for pattern in ZARR_INPUT_PATTERNS)
        tiff_inputs = " ".join(
            f'"$input_dir"/{pattern}' for pattern in TIFF_INPUT_PATTERNS)
        zarr_has_metadata = (
            '[ -s "$image/zarr.json" ] || '
            '{ [ -s "$image/.zgroup" ] && [ -s "$image/.zattrs" ]; }')
        return (
            f"input_dir={input_dir}\n"
            f"for image in {zarr_inputs}; do\n"
            f'  if [ -d "$image" ] && {{ {zarr_has_metadata}; }}; then exit 0; fi\n'
            "done\n"
            f"for image in {tiff_inputs}; do\n"
            '  if [ -f "$image" ] && [ -s "$image" ]; then exit 0; fi\n'
            "done\n"
            'echo "No usable image input in $input_dir after extraction: '
            'expected a nonempty TIFF or a Zarr directory with metadata" >&2\n'
            "exit 1")

    def generate_slurm_job_for_workflow(self,
                                        workflow: str,
                                        substitutes: Dict[str, str],
                                        template: str = "job_template.sh"
                                        ) -> str:
        """
        Generate a Slurm job script for a specific workflow.

        Args:
            workflow (str): The name of the workflow.
            substitutes (Dict[str, str]): A dictionary containing key-value
                pairs for substituting placeholders in the job template.
            template (str, optional): The filename of the job template.
                Defaults to "job_template.sh".

        Returns:
            str: The generated Slurm job script as a string.
        """
        # add workflow to substitutes
        substitutes['jobname'] = workflow
        if not self.inject_gpu_flag:
            substitutes['GPU_FLAG'] = "--nv"
        # grab job template
        template_f = files("resources").joinpath(template)
        with template_f.open('r') as f:
            src = Template(f.read())
            job_script = src.safe_substitute(substitutes)
        return job_script

    def workflow_params_to_subs(self, params) -> Dict[str, str]:
        """
        Convert workflow parameters to substitution dictionary for job script.

        Args:
            params: A dictionary containing workflow parameters.

        Returns:
            Dict[str, str]: A dictionary with parameter names as keys and
                corresponding flags with placeholders as values.
        """
        subs = {}
        flags = []
        for _, param in params.items():
            flag = param['cmd_flag']
            flag = flag + "=\"$" + param['name'].upper() + "\""
            flags.append(flag)
        subs['PARAMS'] = " ".join(flags)
        return subs

    def workflow_template_subs(self, descriptor: Dict) -> Dict[str, str]:
        """Build shared-template substitutions for workflow family differences."""
        optional_env = ""
        if self.env_file_submission:
            optional_env = (
                'BIOMERO_ENV_FILE="${1:-}"\n'
                'if [ -n "$BIOMERO_ENV_FILE" ] && [ -f "$BIOMERO_ENV_FILE" ]; then\n'
                '    . "$BIOMERO_ENV_FILE"\n'
                'fi'
            )

        if self._is_bilayers_workflow(descriptor):
            folder_subs = self.workflow_bilayers_folder_params_to_subs(descriptor)
            return {
                'OPTIONAL_ENV': optional_env,
                'WF_TYPE': 'bilayers',
                'INPARAMS': folder_subs['INPARAMS'],
                'OUTPARAMS': folder_subs['OUTPARAMS'],
                'EXTRAPARAMS': '',
            }

        return {
            'OPTIONAL_ENV': optional_env,
            'WF_TYPE': 'biaflows',
            'INPARAMS': ' '.join([
                '--infolder "$DATA_PATH/data/in"',
                '--gtfolder "$DATA_PATH/data/gt"',
            ]),
            'OUTPARAMS': '--outfolder "$DATA_PATH/data/out"',
            'EXTRAPARAMS': '--local -nmc',
        }

    def get_file_attachment_params(self, workflow: str) -> Dict[str, Dict[str, Any]]:
        """Return only the file-attachment params for a workflow.

        Thin filter over :meth:`get_workflow_parameters`.
        """
        return {
            k: v for k, v in self.get_workflow_parameters(workflow).items()
            if v.get('file_attachment')
        }

    def _is_bilayers_workflow(self, descriptor: Dict) -> bool:
        """Return True if descriptor originated from a bilayers config."""
        return descriptor.get('schema-version', '').startswith('bilayers')

    def _get_bilayers_folder_flags(
            self, descriptor: Dict) -> Tuple[List[str], List[str]]:
        """Return (in_flags, out_flags) — the raw CLI flags that are
        server-set for bilayers workflows.

        in_flags:  non-optional folder-type inputs  → data/in
        out_flags: outputs with an explicit flag, plus inputs with
                   output-dir-set=True               → data/out
        """
        in_flags: List[str] = []
        for inp in descriptor.get('inputs', []):
            if (inp.get('type') in self._FOLDER_INPUT_TYPES
                    and not inp.get('optional', False)
                    and not inp.get('file-attachment')):
                flag = inp.get('command-line-flag', 'None')
                if flag and flag != 'None':
                    in_flags.append(flag)

        out_flags: List[str] = []
        for out in descriptor.get('outputs', []):
            flag = out.get('command-line-flag', 'None')
            if flag and flag != 'None':
                out_flags.append(flag)
        for inp in descriptor.get('inputs', []):
            if inp.get('output-dir-set'):
                flag = inp.get('command-line-flag', 'None')
                if flag and flag != 'None':
                    out_flags.append(flag)

        return in_flags, out_flags

    def _get_server_managed_params(self,
                                   workflow_name: str,
                                   input_data: str) -> Dict[str, Any]:
        """Return the server-injected CLI params that will be baked into the job
        script, so they can be recorded alongside user params in task metadata.

        For bilayers workflows these come from the descriptor's folder_name
        fields (INPARAMS / OUTPARAMS).  For standard biaflows workflows they
        are the fixed template args (--infolder, --outfolder, --gtfolder,
        --local, -nmc).  The descriptor is fetched from the cached GitHub
        session so this adds negligible overhead at runtime.

        Args:
            workflow_name: Name of the workflow.
            input_data: Input data folder name (used to resolve DATA_PATH).

        Returns:
            Dict mapping CLI flag strings to their resolved values.
        """
        data_path = f"{self.slurm_data_path}/{input_data}"
        server_params: Dict[str, Any] = {}
        try:
            descriptor = self.generic_descriptor_from_github(workflow_name)
        except Exception as exc:
            logger.warning(
                f"Could not fetch descriptor for server param recording: {exc}")
            return server_params

        if self._is_bilayers_workflow(descriptor):
            in_flags, out_flags = self._get_bilayers_folder_flags(descriptor)
            for flag in in_flags:
                server_params[flag.lstrip('-')] = f"{data_path}/data/in"
            for flag in out_flags:
                server_params[flag.lstrip('-')] = f"{data_path}/data/out"
        else:
            # Standard biaflows job_template.sh fixed args
            server_params["infolder"] = f"{data_path}/data/in"
            server_params["outfolder"] = f"{data_path}/data/out"
            server_params["gtfolder"] = f"{data_path}/data/gt"
            server_params["local"] = True
            server_params["nmc"] = True

        return server_params

    def workflow_bilayers_folder_params_to_subs(self,
                                                descriptor: Dict
                                                ) -> Dict[str, str]:
        """
        Build INPARAMS and OUTPARAMS substitution strings for bilayers job
        templates.

        Folder inputs (image/file/array/measurement/executable) are mapped to
        ``$DATA_PATH/data/in``.  Outputs with a cli_tag and any parameter
        with ``output_dir_set=True`` (marked ``set-by-server`` after schema
        parsing) are mapped to ``$DATA_PATH/data/out``.

        Args:
            descriptor (Dict): The parsed workflow descriptor.

        Returns:
            Dict[str, str]: Dictionary with keys ``INPARAMS`` and ``OUTPARAMS``.
        """
        in_flags, out_flags = self._get_bilayers_folder_flags(descriptor)
        inparams = [f'{flag}="$DATA_PATH/data/in"' for flag in in_flags]
        outparams = [f'{flag}="$DATA_PATH/data/out"' for flag in out_flags]
        return {
            'INPARAMS': ' '.join(inparams),
            'OUTPARAMS': ' '.join(outparams),
        }

    def update_slurm_scripts(self,
                             generate_jobs: bool = False,
                             env: Optional[Dict[str, str]] = None) -> Result:
        """
        Updates the local copy of the Slurm job submission scripts.

        This function pulls the latest version of the scripts from the Git
        repository and copies them to the slurm_script_path directory.
        Alternatively, it can generate scripts from a template. This is the
        default behavior if no Git repo is provided or can be forced via the
        `generate_jobs` parameter.

        Args:
            generate_jobs (bool): Whether to generate new slurm job scripts
                INSTEAD (of pulling from git). Defaults to False, except
                if no slurm_script_repo is configured.
            env (Dict[str, str], optional): Optional environment variables 
                to set when running the command. Defaults to None.

        Returns:
            Result: The result of the command.
        """
        if not self.slurm_script_repo:
            generate_jobs = True

        if generate_jobs:
            logger.info("Generating Slurm job scripts")
            for wf, job_path in self.slurm_model_jobs.items():
                # generate job script
                # All params in one call; file-attachment ones get type→'string'
                # so the job script uses $VAR placeholders, not typed defaults.
                all_params = self.get_workflow_parameters(wf)
                merged_params = {
                    k: ({**v, 'type': 'string'}
                        if v.get('file_attachment') else v)
                    for k, v in all_params.items()
                }
                descriptor = self.generic_descriptor_from_github(wf)
                template = "job_template.sh"
                subs = {
                    **self.workflow_params_to_subs(merged_params),
                    **self.workflow_template_subs(descriptor),
                }
                job_script = self.generate_slurm_job_for_workflow(
                    wf, subs, template)
                # ensure all dirs exist remotely
                full_path = self.slurm_script_path+"/"+job_path
                job_dir, _ = os.path.split(full_path)
                ssh_recovery.retry(
                    self, lambda: self.run(f"mkdir -p \"{job_dir}\""),
                    "prepare job script directory")
                result = self._publish_job_script(job_script, full_path)
        else:
            cmd = self.get_update_slurm_scripts_command()
            logger.info("Updating Slurm job scripts on Slurm")
            # An interrupted git process may still own its repository.
            # Serialize retries instead of racing its surviving work.
            result = self._run_locked(
                cmd, f"{self.slurm_script_path}{SCRIPT_UPDATE_LOCK_SUFFIX}",
                "update job script repository", env=env)
        return result

    def _publish_job_script(self, job_script: str,
                            full_path: str) -> TransferResult:
        """Upload a generated job script under its final name.

        Concurrent workflows regenerate and publish the same script, so each
        publication stages its upload under its own name: with a shared
        staging file one upload would truncate or rename the other's. The
        name is chosen once, so the retries of this publication reuse it. The
        last rename wins, which is fine because the content is the same.

        Args:
            job_script (str): The script content.
            full_path (str): The final remote path of the script.

        Returns:
            TransferResult: The result of the upload.

        Raises:
            Exception: Whatever the upload raised, after its staging file was
                removed (best effort).
        """
        partial_suffix = f"{TRANSFER_PARTIAL_SUFFIX}-{uuid4().hex}"
        try:
            return ssh_recovery.atomic_put(
                self, io.StringIO(job_script), full_path,
                partial_suffix=partial_suffix)
        except Exception:
            # Nobody reuses a unique staging name, so it would stay forever.
            partial = f"{full_path}{partial_suffix}"
            try:
                removal = self.run(f"rm -f -- {shlex.quote(partial)}",
                                   hide=True, warn=True)
                if removal.ok:
                    logger.info(f"Removed staging file of failed job script "
                                f"upload: {partial}")
                else:
                    logger.warning(f"Could not remove staging file "
                                   f"{partial}: exit code {removal.exited}")
            except Exception as cleanup_error:
                logger.warning(f"Could not remove staging file {partial}: "
                               f"{cleanup_error}")
            raise

    def get_workflow(self, workflow_id: Any) -> WorkflowRun:
        """Read a workflow from the workflow tracker.

        Args:
            workflow_id (Any): ID of the workflow.

        Returns:
            WorkflowRun: The workflow aggregate.
        """
        return self.workflowTracker.repository.get(UUID(str(workflow_id)))

    def get_task(self, task_id: Any) -> Task:
        """Read a task from the workflow tracker.

        Args:
            task_id (Any): ID of the task.

        Returns:
            Task: The task aggregate.
        """
        return self.workflowTracker.repository.get(task_id)

    def get_workflow_tasks(self, workflow_id: Any, *,
                           task_name: Optional[str] = None,
                           input_data: Optional[str] = None) -> List[Task]:
        """Read the tasks of a workflow from the workflow tracker.

        Args:
            workflow_id (Any): ID of the workflow, as UUID or string.
            task_name (Optional[str]): Only return tasks with this name.
            input_data (Optional[str]): Only return tasks with this input data.

        Returns:
            List[Task]: The matching task aggregates, in workflow order;
                empty when workflow tracking is disabled.
        """
        if isinstance(self.workflowTracker, NoOpWorkflowTracker):
            logger.debug("Workflow tracking is disabled: no tasks to read")
            return []
        workflow = self.get_workflow(workflow_id)
        tasks = [self.get_task(task_id) for task_id in workflow.tasks]
        return [task for task in tasks
                if (task_name is None or task.task_name == task_name)
                and (input_data is None or task.input_data == input_data)]

    @staticmethod
    def get_submission_job_name(task_id: Any) -> str:
        """Return the Slurm job name that identifies a task's submission.

        A job whose submission reply was lost is found again by this name.

        Args:
            task_id (Any): ID of the task.

        Returns:
            str: The job name, for example ``biomero-<task id>``.
        """
        return f"{SUBMISSION_JOB_NAME_PREFIX}{UUID(str(task_id))}"

    def get_submission_state_prefix(self, task_id: Any) -> str:
        """Return the remote path prefix of a task's submission receipts.

        Args:
            task_id (Any): ID of the task.

        Returns:
            str: ``<slurm_data_path>/.biomero-recovery/<task id>``.
        """
        return posixpath.join(
            self.slurm_data_path, SUBMISSION_STATE_DIRECTORY, str(task_id))

    def _task_is_finished(self, task: Task) -> bool:
        """Tell whether a task is over, so that it cannot be resumed.

        A task is over when it was completed or failed (its outputs were
        processed), when its job ended without success (failed, cancelled,
        timed out ...) and was not requeued by Slurm, or when its submission
        failed (job id -1). A job that COMPLETED but whose task is not
        completed yet is not over: after a crash the workflow adopts that job
        and processes its outputs, instead of running the analysis a second
        time.
        """
        submission_failed = bool(task.job_ids) and all(
            int(job_id) <= 0 for job_id in task.job_ids)
        return (task.result_message is not None
                or (SlurmJob.ended_without_success(task.status)
                    and not self._task_job_was_requeued(task))
                or submission_failed)

    def _task_job_was_requeued(self, task: Task) -> bool:
        """Tell whether Slurm requeued the job of a task after it ended."""
        ended_state = SlurmJob.state_name(task.status)
        if ended_state not in REQUEUEABLE_JOB_STATES:
            return False
        for job_id in self.positive_job_ids(task.job_ids):
            requeued_state = self.find_requeued_job_state(job_id)
            if requeued_state is not None:
                logger.info(f"Slurm job {job_id} of task {task.id} was "
                            f"requeued after {ended_state} (now "
                            f"{requeued_state}); resuming it")
                return True
        logger.info(f"Task {task.id} ended in {ended_state} and its job was "
                    "not requeued; not resuming it")
        return False

    def _find_resumable_task(self, wf_id: Any, name: str,
                             input_data: str) -> Optional[Task]:
        """Find the unfinished task that a repeated submission continues.

        Identity is (workflow, task name, input) among the tasks that are not
        over. A finished task never matches: running the same workflow on the
        same input again is a new run, which must not adopt the old job.

        Args:
            wf_id (Any): ID of the workflow.
            name (str): Task name.
            input_data (str): Task input.

        Returns:
            Optional[Task]: The task to continue, or None.

        Raises:
            RuntimeError: If more than one unfinished task matches.
        """
        unfinished_tasks = [
            task for task in self.get_workflow_tasks(
                wf_id, task_name=name, input_data=input_data)
            if not self._task_is_finished(task)]
        if not unfinished_tasks:
            return None
        if len(unfinished_tasks) > 1:
            task_ids = ", ".join(str(task.id) for task in unfinished_tasks)
            raise RuntimeError(
                f"Several unfinished '{name}' tasks for {input_data} in "
                f"workflow {wf_id} ({task_ids}); fail or complete all but "
                "one, then resume")
        return unfinished_tasks[0]

    def _submission_task(self, wf_id: Any, name: str, version: str,
                         input_data: str, params: Dict) -> Optional[UUID]:
        """Return the task for a submission: the unfinished one, or a new one.

        Args:
            wf_id (Any): ID of the workflow.
            name (str): Task name.
            version (str): Task version.
            input_data (str): Task input.
            params (Dict): Task parameters.

        Returns:
            Optional[UUID]: The task ID; None when tracking is off.

        Raises:
            RuntimeError: If the unfinished task has other parameters, or
                several unfinished tasks match.
        """
        tracker = self.workflowTracker
        if not isinstance(tracker, NoOpWorkflowTracker):
            resumable_task = self._find_resumable_task(
                wf_id, name, input_data)
            if resumable_task is not None:
                if (resumable_task.task_version != version
                        or resumable_task.params != params):
                    raise RuntimeError(
                        f"The parameters of task {resumable_task.id} "
                        f"({name} on {input_data}) changed on resume; "
                        "fail the task to start a new run")
                logger.info(f"Resuming task {resumable_task.id} ({name} on "
                            f"{input_data}) of workflow {wf_id}")
                return resumable_task.id
        return tracker.add_task_to_workflow(
            wf_id, name, version, input_data, params)

    @staticmethod
    def _command_digest(sbatch_command: str,
                        env: Optional[Dict[str, str]]) -> str:
        """Hash a submission, to notice when a resume uses another command."""
        canonical = json.dumps([sbatch_command, env or {}], sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _run_locked(self, script: str, lock_file: str, description: str,
                    env: Optional[Dict[str, str]] = None,
                    accepted_exit_codes: Tuple[int, ...] = (0,)) -> Result:
        """Run a script on the cluster under a lock, repeating it safely.

        The script must be safe to ask twice (see ``remote_scripts``). A
        lock held elsewhere, or the exit code ``REMOTE_BUSY_EXIT_CODE``, makes
        the call wait and ask again within the recovery window; a lost
        connection is recovered the same way.

        Args:
            script (str): The shell script.
            lock_file (str): Remote path of the lock file; its directory is
                created if needed.
            description (str): What the script does, for logs and errors.
            env (Optional[Dict[str, str]]): Environment variables.
            accepted_exit_codes (Tuple[int, ...]): Exit codes that count as a
                result; any other nonzero code raises.

        Returns:
            Result: The result of the script.

        Raises:
            UnexpectedExit: If the script failed on the cluster.
            ssh_recovery.RemoteOperationStillPending: If the operation was
                still busy when the waiting time ended (also with a window
                of 0).
            RuntimeError: If a command was not found (exit 127), which most
                often is the lock command.
        """
        locked_script = remote_scripts.locked_script(
            self.slurm_lock_cmd, lock_file, script, LOCK_WAIT_SECONDS)
        lock_directory = shlex.quote(posixpath.dirname(lock_file))
        command = f"mkdir -p {lock_directory} && {locked_script}"

        def attempt() -> Result:
            result = self.run_commands(
                [command], env=env, warn=True, log_level=logging.DEBUG)
            if result.exited == REMOTE_BUSY_EXIT_CODE:
                logger.info(f"{description} is busy or not yet visible on "
                            "Slurm; asking again")
                raise ssh_recovery.RecoveryPending(
                    f"{description} is locked by another operation or not "
                    f"yet visible in Slurm. {result.stderr.strip()}")
            if result.exited == COMMAND_NOT_FOUND_EXIT_CODE:
                raise RuntimeError(
                    f"{description}: a command was not found on the cluster "
                    f"(exit 127). The lock command is "
                    f"{self.slurm_lock_cmd!r} (setting slurm_lock_cmd, "
                    "BIOMERO_SLURM_LOCK_CMD); Slurm setup checks that it "
                    f"exists. Output: {result.stderr.strip()}") from None
            if not result.ok and result.exited not in accepted_exit_codes:
                raise UnexpectedExit(result)
            return result

        return ssh_recovery.retry(self, attempt, description)

    def submit_job_once(self, sbatch_command: str, state_prefix: str, *,
                        job_name: str, env: Optional[Dict[str, str]] = None,
                        raise_on_rejection: bool = True,
                        verify_command_unchanged: bool = True) -> Result:
        """Submit a Slurm job exactly once, even when the SSH reply is lost.

        This is the one submit-exactly-once implementation, for workflows,
        conversions and helper jobs. It runs the submission under a remote
        lock with receipt files (see ``remote_scripts.submit_once_script``):
        asked again, it adopts the job already submitted, finds a job whose
        reply was lost by its name in Slurm, and never runs ``sbatch`` again
        while an earlier attempt may have created a job. The lock command is
        ``slurm_lock_cmd``; ``sacct`` must be available.

        Args:
            sbatch_command (str): The submission command (any ``sbatch`` ...).
                It must use ``job_name`` as its Slurm job name.
            state_prefix (str): Remote path prefix of the receipt files; see
                ``get_submission_state_prefix``.
            job_name (str): The Slurm job name of this submission.
            env (Optional[Dict[str, str]]): Environment variables for the
                command.
            raise_on_rejection (bool): Raise ``UnexpectedExit`` when sbatch
                refuses the job (default), and keep a receipt that repeats
                that answer. When False, return the failed ``Result`` and
                forget the attempt, so that a later call submits again.
            verify_command_unchanged (bool): Stop when a recorded submission
                used a different command (default).

        Returns:
            Result: ``stdout`` is ``Submitted batch job <id>``; see
                ``extract_job_id``. A refused job gives a failed Result when
                ``raise_on_rejection`` is False.

        Raises:
            UnexpectedExit: If sbatch refused the job, or the script failed.
            ssh_recovery.SSHRecoveryTimeout: If the connection did not
                recover in time.
            ssh_recovery.RemoteOperationStillPending: If the submission is
                still locked or its job is not visible in Slurm after the
                waiting time. Nothing is submitted again.
        """
        logger.info(f"Submitting Slurm job {job_name} once "
                    f"(receipts {state_prefix}.*)")
        submit_script = remote_scripts.submit_once_script(
            sbatch_command, state_prefix, job_name,
            self._command_digest(sbatch_command, env),
            verify_command_unchanged=verify_command_unchanged,
            remember_rejection=raise_on_rejection)
        accepted_exit_codes = (
            (0,) if raise_on_rejection else (0, SUBMISSION_REJECTED_EXIT_CODE))
        result = self._run_locked(
            submit_script, f"{state_prefix}.lock", f"submit {job_name}",
            env=env, accepted_exit_codes=accepted_exit_codes)
        logger.info(f"Slurm job {job_name}: {result.stdout.strip()}")
        return result

    def _adopt_recorded_job(self, task_id: Any,
                            recorded_job_ids: List[Any]) -> Result:
        """Return the job that a task recorded, instead of submitting again.

        Raises:
            RuntimeError: If the task recorded several jobs or a failure.
        """
        job_ids = {int(job_id) for job_id in recorded_job_ids}
        if len(job_ids) != 1 or min(job_ids) <= 0:
            raise RuntimeError(
                f"Task {task_id} recorded the job ids {sorted(job_ids)}: "
                "ambiguous or failed; reconcile it first")
        (recorded_job_id,) = job_ids
        logger.info(f"Adopting recorded Slurm job {recorded_job_id} of task "
                    f"{task_id}; not submitting again")
        return Result(connection=self, exited=0,
                      stdout=f"Submitted batch job {recorded_job_id}\n")

    def _submit_tracked(self, command: str, env: Dict[str, str],
                        task_id: Optional[UUID]) -> Result:
        """Submit the job of a tracked task exactly once.

        A job already recorded on the task is adopted. Without a task there
        is no durable identity to find a lost submission again, so the
        command runs once and is never repeated.

        Args:
            command (str): The submission command.
            env (Dict[str, str]): Environment variables for the command.
            task_id (Optional[UUID]): The tracked task, or None.

        Returns:
            Result: ``stdout`` is ``Submitted batch job <id>``.
        """
        if not task_id:
            logger.debug("No tracked task: submitting without recovery of a "
                         "lost sbatch reply")
            return self.run_commands([command], env)
        recorded_job_ids = self.get_task(task_id).job_ids
        if recorded_job_ids:
            return self._adopt_recorded_job(task_id, recorded_job_ids)
        return self.submit_job_once(
            command, self.get_submission_state_prefix(task_id),
            job_name=self.get_submission_job_name(task_id), env=env)

    def _record_submission(self, task_id: Optional[UUID],
                           slurm_job_id: int, result: Result) -> None:
        """Record the outcome of a submission on its task, once.

        After the event store holds the outcome, the receipt files on the
        cluster are no longer needed and are removed.

        Args:
            task_id (Optional[UUID]): The tracked task, or None.
            slurm_job_id (int): The job ID, or -1 if none was submitted.
            result (Result): The submission result.
        """
        if not task_id:
            return
        if slurm_job_id in self.get_task(task_id).job_ids:
            logger.debug(f"Job {slurm_job_id} is already recorded on task "
                         f"{task_id}")
        else:
            self.workflowTracker.start_task(task_id)
            self.workflowTracker.add_job_id(task_id, slurm_job_id)
            self.workflowTracker.add_result(task_id, result)
        self.remove_submission_receipts(
            self.get_submission_state_prefix(task_id))

    def remove_submission_receipts(self, state_prefix: str) -> None:
        """Remove the receipt files of a submission whose outcome is recorded.

        Call this once the event store holds the job ID (or the failure): the
        files are then no longer needed. A failure is only logged, as the
        files are harmless leftovers.

        Args:
            state_prefix (str): Remote path prefix of the receipt files; see
                ``get_submission_state_prefix``.
        """
        remove_cmd = remote_scripts.remove_state_files_command(state_prefix)
        try:
            ssh_recovery.retry(
                self, lambda: self.run_commands([remove_cmd], log_stdout=False),
                "remove submission receipts")
            logger.debug(f"Removed the submission receipts {state_prefix}.*")
        except Exception as error:
            logger.warning(f"Could not remove the submission receipts "
                           f"{state_prefix}.*: {error}")

    def run_workflow(self,
                     workflow_name: str,
                     workflow_version: str,
                     input_data: str,
                     email: Optional[str] = None,
                     time: Optional[str] = None,
                     wf_id: Optional[UUID] = None,
                     output_settings: Optional[Dict] = None,
                     **kwargs
                     ) -> Tuple[Result, int, UUID, UUID]:
        """
        Run a specified workflow on Slurm using the given parameters.

        Args:
            workflow_name (str): Name of the workflow to execute.
            workflow_version (str): Version of the workflow (image version 
                on Slurm).
            input_data (str): Name of the input data folder containing input
                image files.
            email (str, optional): Email address for Slurm job notifications.
            time (str, optional): Time limit for the Slurm job in the 
                format HH:MM:SS.
            wf_id (UUID, optional): Workflow ID for tracking purposes. If not provided, a new one is created.
            **kwargs: Additional keyword arguments for the workflow.

        Returns:
            Tuple[Result, int, UUID, UUID]:
                A tuple containing the result of starting the workflow job, 
                the Slurm job ID, the workflow ID, and the task ID. 
                If the Slurm job ID could not be extracted, it returns -1 for the job ID.

        Note:
            The Slurm job ID is extracted from the result of the `run_commands` method. 
            If `track_workflows` is enabled, workflow and task tracking is performed.
        """
        if not wf_id:
            wf_id = self.workflowTracker.initiate_workflow(
                workflow_name,
                workflow_version,
                -1,
                -1
            )
        # Enrich stored params with server-managed CLI args so the full
        # command is reproducible from task metadata alone.
        server_params = self._get_server_managed_params(
            workflow_name, input_data)
        # user kwargs take precedence
        recorded_params = {**server_params, **kwargs}
        if output_settings:
            recorded_params["output_settings"] = output_settings

        task_id = self._submission_task(
            wf_id,
            workflow_name,
            workflow_version,
            input_data,
            recorded_params)
        logger.debug(f"Using task {task_id} of workflow {wf_id}")

        submission_job_name = (
            self.get_submission_job_name(task_id) if task_id else None)
        sbatch_cmd, sbatch_env = self.get_workflow_command(
            workflow_name, workflow_version, input_data, email, time,
            submission_job_name=submission_job_name, **kwargs)
        print(f"Running {workflow_name} job on {input_data} on Slurm:\
            {sbatch_cmd} w/ {sbatch_env}")
        logger.info(f"Running {workflow_name} job on {input_data} on Slurm")
        res = self._submit_tracked(sbatch_cmd, sbatch_env, task_id)
        slurm_job_id = self.extract_job_id(res)
        self._record_submission(task_id, slurm_job_id, res)

        return res, slurm_job_id, wf_id, task_id

    def run_workflow_job(self,
                         workflow_name: str,
                         workflow_version: str,
                         input_data: str,
                         email: Optional[str] = None,
                         time: Optional[str] = None,
                         wf_id: Optional[UUID] = None,
                         output_settings: Optional[Dict] = None,
                         **kwargs
                         ) -> SlurmJob:
        """
        Run a specified workflow on Slurm using the given parameters and return a SlurmJob instance.

        Args:
            workflow_name (str): Name of the workflow to execute.
            workflow_version (str): Version of the workflow (image version on Slurm).
            input_data (str): Name of the input data folder containing input image files.
            email (str, optional): Email address for Slurm job notifications.
            time (str, optional): Time limit for the Slurm job in the format HH:MM:SS.
            wf_id (UUID, optional): Workflow ID for tracking purposes. If not provided, a new one is created.
            output_settings (dict, optional): Selected output settings for results import.
            **kwargs: Additional keyword arguments for the workflow.

        Returns:
            SlurmJob: A SlurmJob instance representing the started workflow job.
        """
        result, job_id, wf_id, task_id = self.run_workflow(
            workflow_name, workflow_version, input_data, email, time, wf_id,
            output_settings=output_settings,
            **kwargs)
        return SlurmJob(result, job_id, wf_id, task_id)

    def run_conversion_workflow_job(self,
                                    folder_name: str,
                                    source_format: str = 'zarr',
                                    target_format: str = 'tiff',
                                    wf_id: UUID = None
                                    ) -> SlurmJob:
        """
        Run the data conversion workflow on Slurm using the given data folder.

        Args:
            folder_name (str): The name of the data folder containing source format files.
            source_format (str): Source data format for conversion (default is 'zarr').
            target_format (str): Target data format after conversion (default is 'tiff').

        Returns:
            SlurmJob:
                the conversion job

        Warning:
            The default implementation only supports conversion from 'zarr' to 'tiff'.
            If using other source or target formats, users must implement and configure
            additional converters themselves.
        """
        # Generate a unique config file name
        config_file = f"config_{folder_name}.txt"

        # Construct all commands to run consecutively
        data_path = f"{self.slurm_data_path}/{folder_name}"
        conversion_cmd, sbatch_env, chosen_converter, version = self.get_conversion_command(
            data_path, config_file, source_format, target_format)

        # Handle both .zarr and .ome.zarr extensions for backward compatibility
        if source_format == 'zarr':
            # Treat each selected Zarr store as one atomic input. Imported
            # OME-Zarr images may contain nested label stores; descending into
            # a matched parent would submit those labels as extra array tasks,
            # racing the parent task that removes its converted input.
            find_cmd = (f"find \"{data_path}/data/in\" -type d "
                        f"\\( -name \"*.zarr\" -o -name \"*.ome.zarr\" \\) "
                        f"-prune -print | "
                        f"awk '{{print NR, $0}}' > \"{config_file}\"")
        else:
            find_cmd = (f"find \"{data_path}/data/in\" "
                        f"-name \"*.{source_format}\" | "
                        f"awk '{{print NR, $0}}' > \"{config_file}\"")

        preparation_commands = [
            find_cmd,
            f"N=$(wc -l < \"{config_file}\")",
            f"echo \"Number of .{source_format} files: $N\"",
        ]
        logger.debug(f"wf_id: {wf_id}")
        if not wf_id:
            wf_id = self.workflowTracker.initiate_workflow(
                "conversion",
                -1,
                -1,
                -1
            )
        logger.debug(f"wf_id: {wf_id}")
        task_id = self._submission_task(
            wf_id,
            f"convert_{source_format}_to_{target_format}".upper(),
            version,
            data_path,
            sbatch_env
        )

        if task_id:
            # The job name identifies this task's submission in Slurm; only
            # the command changes, not the environment.
            conversion_cmd, sbatch_env, _, _ = self.get_conversion_command(
                data_path, config_file, source_format, target_format,
                submission_job_name=self.get_submission_job_name(task_id))
        commands = [*preparation_commands, conversion_cmd]

        # Run all commands consecutively.
        # The final command is the sbatch submission. If sbatch rejects the
        # job (e.g. an invalid --reservation/--partition) or an earlier command
        # in the chain fails, run_commands raises UnexpectedExit. In that case
        # NO Slurm job is created, so there is NO Slurm log file to fetch
        # later: the only diagnostic is the failed command's own stderr/stdout
        # (e.g. "sbatch: error: Batch job submission failed: Requested
        # reservation is invalid"). Catch it, log it explicitly, and fall
        # through with the failed Result so we return a SlurmJob with ok=False
        # (job_id=-1) instead of a raw traceback. The caller can then surface
        # the reason via slurmJob.get_error().
        try:
            res = self._submit_tracked(
                " && ".join(commands), sbatch_env, task_id)
        except UnexpectedExit as e:
            res = e.result
            logger.error(
                "Conversion submission failed before a Slurm job was created "
                "(exit code %s). No Slurm job was submitted, so there is no "
                "Slurm log file to retrieve; the error is in the command "
                "output below. Common cause: an invalid sbatch parameter such "
                "as a non-existent --reservation or --partition.",
                getattr(res, "exited", "unknown"))
            logger.error("Failed conversion command:\n%s",
                         getattr(res, "command", None) or " && ".join(commands))
            logger.error("stderr:\n%s", getattr(res, "stderr", ""))
            logger.error("stdout:\n%s", getattr(res, "stdout", ""))

        slurm_job_id = self.extract_job_id(res)
        if slurm_job_id < 0:
            logger.error(
                "No Slurm job id could be extracted from the conversion "
                "submission (job was not submitted). Conversion task %s will "
                "be marked failed; there is no Slurm-side log for this job.",
                task_id)

        self._record_submission(task_id, slurm_job_id, res)

        # The conversion is submitted with --output=omero-%A_%a.log, so its
        # log(s) live next to the workflow logs as omero-<jobid>_*.log. Track
        # that glob so cleanup removes exactly those files and the OMERO
        # scripts can fetch/upload the conversion log (also on failure).
        conversion_log = self._CONVERTER_LOGFILE.format(
            slurm_job_id=slurm_job_id).replace('"', '')

        return SlurmJob(res, slurm_job_id, wf_id, task_id,
                        log_file=conversion_log)

    def extract_job_id(self, result: Result) -> int:
        """
        Extract the Slurm job ID from the result of a command.

        Args:
            result (Result): The result of a command execution.

        Returns:
            int:
                The Slurm job ID extracted from the result,
                or -1 if not found.
        """
        stdout = result.stdout
        if not isinstance(stdout, str):
            return -1
        submitted = re.search(r"Submitted batch job\s+(\d+)", stdout)
        if submitted:
            return int(submitted.group(1))
        # ``sbatch --parsable`` prints ``<jobid>[;<cluster>]``.
        parsable = re.fullmatch(r"\s*(\d+)(?:;[^\s]+)?\s*", stdout)
        return int(parsable.group(1)) if parsable else -1

    def get_update_slurm_scripts_command(self) -> str:
        """Generate the command to update the Git repository containing
        the Slurm scripts, if necessary.

        Returns:
            str:
                A string containing the Git command
                to update the Slurm scripts.
        """
        update_cmd = f"git -C \"{self.slurm_script_path}\" pull"
        return update_cmd

    def check_job_status(self,
                         slurm_job_ids: List[int],
                         env: Optional[Dict[str, str]] = None
                         ) -> Tuple[Dict[int, str], Optional[Result]]:
        """
        Check the status of Slurm jobs with the given job IDs.

        Note: This doesn't return job arrays individually.
        It takes the last value returned for those sub ids 
        (generally the one still PENDING).

        Args:
            slurm_job_ids (List[int]): The job IDs of the Slurm jobs to check.
            env (Dict[str, str], optional): Optional environment variables to
                set when running the command. Defaults to None.

        Returns:
            Tuple[Dict[int, str], Optional[Result]]:
                A tuple containing the status per input ID and the result of
                the command execution. Without any valid (positive integer)
                job ID nothing is run: it returns ``({}, None)``.

        Raises:
            SSHException: If the command fails, or sacct returns no job rows
                after ``job_status_attempts`` attempts.
        """
        valid_job_ids = self.positive_job_ids(slurm_job_ids)
        if not valid_job_ids:
            return {}, None

        cmd = self.get_job_status_command(valid_job_ids)
        logger.info(f"Getting status of {valid_job_ids} on Slurm")
        for retry_status in range(1, self.job_status_attempts + 1):
            result = self.run_commands_read_only([cmd], env=env)
            logger.info(result)
            if not result.ok:
                error = f"Result is not ok: {result}"
                logger.error(error)
                raise SSHException(error)
            job_status_dict = self._parse_job_statuses(result.stdout)
            if job_status_dict:
                logger.debug(f"Job statuses: {job_status_dict}")
                # sacct queries on 'JobIdRaw', which for job arrays is a
                # sum: 'JobId' 11_2 is 'JobIdRaw' 13, so asking for 13
                # before it exists can return 11_2's row instead. A job we
                # asked about but did not get a row for is therefore
                # reported as still pending, never as an unknown state:
                # callers treat an unrecognized state as a failure.
                result_dict = {}
                for job_id in valid_job_ids:
                    if job_id not in job_status_dict:
                        logger.debug(f"Missing job {job_id} in our "
                                     f"results! Reporting it as PENDING.")
                    result_dict[job_id] = job_status_dict.get(
                        job_id, 'PENDING')
                return result_dict, result
            logger.debug(f"Attempt {retry_status} getting status of "
                         f"{valid_job_ids}: sacct returned no job rows")
            if retry_status < self.job_status_attempts:
                timesleep.sleep(self.job_status_retry_seconds)

        # No rows at all is not a state: a job that left the accounting (or a
        # wrong ID) would otherwise be polled forever.
        raise SSHException(
            f"Slurm sacct returned no job rows for {valid_job_ids} after "
            f"{self.job_status_attempts} attempts")

    @staticmethod
    def _parse_job_statuses(sacct_output: str) -> Dict[int, str]:
        """Parse ``sacct -n -o JobId,State,End`` output into a state per job.

        Array task IDs (``11_2``) count for their array job (``11``). Lines
        that do not start with a job ID are skipped and logged.

        Args:
            sacct_output (str): The stdout of the sacct command.

        Returns:
            Dict[int, str]: The state per job ID; empty if there are no rows.
        """
        job_status_dict = {}
        for line in (sacct_output or "").splitlines():
            parts = line.split()
            if not parts:
                continue
            try:
                job_id = int(parts[0].split('_')[0])
            except ValueError:
                logger.warning(f"Ignoring sacct line without job ID: {line}")
                continue
            if len(parts) < 2:
                logger.warning(f"Ignoring sacct line without state: {line}")
                continue
            job_status_dict[job_id] = parts[1]
        return job_status_dict

    @staticmethod
    def positive_job_ids(slurm_job_ids: List) -> List[int]:
        """
        Keep the entries that are valid Slurm job IDs: positive integers.

        Args:
            slurm_job_ids (List): Job IDs as numbers or strings; None and
                values that are not numbers (such as the -1 that
                ``extract_job_id`` returns for "not found") are dropped.

        Returns:
            List[int]: The valid job IDs, in the original order.
        """
        valid_job_ids = []
        for job_id in slurm_job_ids:
            try:
                if job_id is not None and int(job_id) > 0:
                    valid_job_ids.append(int(job_id))
            except (ValueError, TypeError):
                continue
        return valid_job_ids

    def cancel_slurm_jobs(self, slurm_job_ids: List[int]) -> Optional[Result]:
        """
        Cancel Slurm jobs, for example when the workflow they belong to is
        cancelled.

        Cancelling a job that already ended is not an error for the caller: the
        job is gone either way, so this logs what Slurm answered and returns
        the result instead of raising.

        The command restricts ``scancel`` to jobs owned by the cluster account
        BIOMERO connects with (``--user``, which Slurm documents as "restrict
        the scancel operation to jobs owned by the given user"). An account
        with Slurm operator, admin or coordinator rights may otherwise cancel
        other users' jobs, so a wrong or stale job ID can never hit a job that
        is not BIOMERO's. It uses ``--user="$USER"`` rather than ``--me``,
        which older Slurm versions lack.

        Args:
            slurm_job_ids (List[int]): The job IDs of the jobs to cancel.

        Returns:
            Result: The result of the ``scancel`` command, or None when none
                of the IDs is a valid job ID.
        """
        valid_job_ids = self.positive_job_ids(slurm_job_ids)
        if not valid_job_ids:
            logger.debug(f"No valid Slurm job to cancel in {slurm_job_ids}")
            return None
        cancel_cmd = self._CANCEL_JOBS_CMD.format(
            slurm_job_ids=" ".join(str(job_id) for job_id in valid_job_ids))
        logger.info(f"Cancelling Slurm jobs {valid_job_ids}")
        result = self.run_commands([cancel_cmd], warn=True)
        if not result.ok:
            logger.warning(f"scancel of {valid_job_ids} reported: "
                           f"{result.stderr or result.stdout}")
        return result

    def find_requeued_job_state(self, slurm_job_id: int) -> Optional[str]:
        """Return the state of a job that Slurm requeued, or None.

        After NODE_FAIL or PREEMPTED, Slurm can requeue a job under the same
        job ID, while sacct may still report the ended attempt. squeue shows
        the job's current state; the requeue can lag a little behind, so the
        job is asked about once more after ``REQUEUE_RECHECK_SECONDS``.

        Args:
            slurm_job_id (int): The job ID.

        Returns:
            Optional[str]: The queue state (e.g. ``PENDING``), or None if the
                job ended or left the queue.

        Raises:
            SSHException: If squeue failed for another reason (for example an
                unreachable controller), which says nothing about the job.
        """
        queue_state_cmd = self._QUEUE_STATE_CMD.format(
            slurm_job_id=slurm_job_id)
        for check in range(2):
            if check:
                logger.debug(f"Job {slurm_job_id} is not requeued (yet); "
                             f"asking again in {REQUEUE_RECHECK_SECONDS}s")
                timesleep.sleep(REQUEUE_RECHECK_SECONDS)
            # warn: squeue fails for a job that already left the queue.
            result = self.run_commands_read_only([queue_state_cmd], warn=True)
            if result.ok:
                active_states = [state for state in result.stdout.split()
                                 if not SlurmJob.is_terminal(state)]
                if active_states:
                    return active_states[0]
                continue
            squeue_error = f"{result.stderr or ''}{result.stdout or ''}"
            if self._UNKNOWN_JOB_ERROR not in squeue_error:
                raise SSHException(
                    f"squeue could not tell whether job {slurm_job_id} was "
                    f"requeued: {squeue_error.strip()}")
            logger.debug(f"squeue no longer knows job {slurm_job_id}")
        return None

    def get_job_status_command(self, slurm_job_ids: List[int]) -> str:
        """
        Return the Slurm command to get the status of jobs with the given
        job IDs.

        Args:
            slurm_job_ids (List[int]): The job IDs of the jobs to check.

        Returns:
            str: 
                The Slurm command to get the status of the jobs.
        """
        # concat multiple jobs if needed
        slurm_job_id = " -j ".join([str(id) for id in slurm_job_ids])
        return self._JOB_STATUS_CMD.format(slurm_job_id=slurm_job_id)

    def extract_data_location_from_log(self, slurm_job_id: str = None,
                                       logfile: str = None) -> str:
        """Read SLURM job logfile to find location of the data.

        One of the parameters is required, either id or file.

        Args:
            slurm_job_id (str): Id of the slurm job
            logfile (str): Path to the logfile

        Returns:
            str: Data location according to the log

        Raises:
            SSHException: If there is an issue with the command execution.
        """
        if logfile is None and slurm_job_id is not None:
            logfile = self._LOGFILE
            logfile = logfile.format(slurm_job_id=slurm_job_id)
        cmd = self._LOGFILE_DATA_CMD.format(log_file=logfile)
        result = self.run_commands_read_only([cmd])
        if result.ok:
            return result.stdout
        else:
            raise SSHException(result)

    def extract_parts_from_url(self, input_url: str) -> Tuple[List[str], str]:
        """
        Extract the repository and branch information from the input URL.

        Args:
            input_url (str): The input GitHub URL.

        Returns:
            Tuple[List[str], str]:
                The list of url parts and the branch/version.
                If no branch is found, it will return "master"

        Raises:
            ValueError: If the input URL is not a valid GitHub URL.
        """
        url_parts = input_url.split("/")
        if len(url_parts) < 5 or url_parts[2] != "github.com":
            raise ValueError("Invalid GitHub URL")

        if "tree" in url_parts:
            # Case: URL contains a branch
            branch_index = url_parts.index("tree") + 1
            branch = url_parts[branch_index]
        else:
            # Case: URL does not specify a branch
            branch = "master"

        return url_parts, branch

    def parse_docker_image_version(self, image: str) -> Tuple[str, str]:
        """
        Parses the Docker image string to extract the image name and version tag.

        Args:
            image (str): The Docker image string in the format 'image_name:version'.

        Returns:
            tuple: A tuple containing:
                - version (str or None): The version tag if present, otherwise None.
                - image_name (str): The image name if matched, otherwise the original image string.
        """
        # Regular expression to match image:tag format
        pattern = r'^([^:]+)(?::([^:]+))?$'
        match = re.match(pattern, image)

        if match:
            image_name, version = match.groups()
            return version if version else None, image_name
        else:
            return None, image

    def convert_url(self, input_url: str, ext: str = ".json") -> str:
        """
        Convert the input GitHub URL to an output URL that retrieves
        the 'descriptor.json' file in raw format.

        Args:
            input_url (str): The input GitHub URL.
            ext (str): (Optional) The input file extension.

        Returns:
            str: The output URL to the 'descriptor.json' file.

        Raises:
            ValueError: If the input URL is not a valid GitHub URL.
        """
        url_parts, branch = self.extract_parts_from_url(input_url)

        # Construct the output URL by combining the extracted information
        # with the desired file path
        output_url = f"https://github.com/{url_parts[3]}/{url_parts[4]}/raw/{branch}/descriptor{ext}"

        return output_url

    def _parse_descriptor_from_repo(self, repo_url: str, name: str) -> Dict:
        """Fetch and parse a descriptor from a GitHub repository URL.

        Tries ``descriptor.json``, ``descriptor.yaml``, and ``config.yaml``
        in that order, then parses via :class:`DescriptorParserFactory`.

        Args:
            repo_url (str): GitHub repository URL (may include ``/tree/<ref>``).
            name (str): Logical name passed to the parser (e.g. workflow key).

        Returns:
            Dict: Descriptor in biomero-schema format
                  (``model_dump(by_alias=True)``).

        Raises:
            ValueError: If no descriptor file is found or the URL is invalid.
        """
        url_parts, branch = self.extract_parts_from_url(repo_url)
        base = (f"https://github.com/{url_parts[3]}/{url_parts[4]}"
                f"/raw/{branch}")
        github_session = self.get_or_create_github_session()

        # Detect a direct-descriptor URL: any path segments after the branch.
        # Example: .../tree/v0.0.3/descriptor.json  → fetch that exact file.
        # Example: .../tree/v0.0.3/config.yaml       → fetch that exact file.
        # Plain tree URL (.../tree/v0.0.3) → file_path_parts is empty → fall
        # through to auto-discovery (backward-compatible).
        file_path_parts: List[str] = []
        if "tree" in url_parts:
            branch_index = url_parts.index("tree") + 1
            file_path_parts = [part for part in url_parts[branch_index + 1:] if part]

        if file_path_parts:
            file_path = "/".join(file_path_parts)
            direct_url = f"{base}/{file_path}"
            ghfile = github_session.get(direct_url)
            if not ghfile.ok:
                if ghfile.status_code in (403, 429):
                    raise ValueError(
                        f"GitHub rate limit exceeded (HTTP {ghfile.status_code}) — "
                        f"please wait a few minutes and try again: {repo_url}"
                    )
                raise ValueError(
                    f"No descriptor file found for repository: {repo_url} "
                    f"(HTTP {ghfile.status_code})"
                )
            filename = file_path_parts[-1]
            logger.debug(
                f"Descriptor found: {file_path} (direct URL,"
                f" cached={ghfile.from_cache})")
            raw = (ghfile.json() if filename.endswith(".json")
                   else yaml.safe_load(ghfile.text))
            return DescriptorParserFactory.parse_descriptor(
                raw, name=name
            ).model_dump(by_alias=True)

        for filename in ("descriptor.json", "descriptor.yaml", "config.yaml"):
            ghfile = github_session.get(f"{base}/{filename}")
            if ghfile.status_code in (403, 429):
                raise ValueError(
                    f"GitHub rate limit exceeded (HTTP {ghfile.status_code}) — "
                    f"please wait a few minutes and try again: {repo_url}"
                )
            if not ghfile.ok:
                continue
            logger.debug(
                f"Descriptor found: {filename} (cached={ghfile.from_cache})")
            raw = (ghfile.json() if filename.endswith(".json")
                   else yaml.safe_load(ghfile.text))
            return DescriptorParserFactory.parse_descriptor(
                raw, name=name
            ).model_dump(by_alias=True)

        raise ValueError(
            f"No descriptor file found for repository: {repo_url}"
        )

    def generic_descriptor_from_github(self, workflow: str) -> Dict:
        """
        Pull the workflow descriptor from GitHub and convert to generic format.

        Args:
            workflow (str): Workflow name (looked up in ``slurm_model_repos``) or
                a direct GitHub repository URL.

        Returns:
            Dict: The descriptor in biomero-schema format.

        Raises:
            ValueError: If no descriptor file is found or the URL is invalid.
        """
        git_repo = self.slurm_model_repos.get(workflow, workflow)
        logger.debug(f"Pull workflow: {workflow}: {git_repo}")
        return self._parse_descriptor_from_repo(git_repo, workflow)

    def get_workflow_parameters(self,
                                workflow: str) -> Dict[str, Dict[str, Any]]:
        """
        Retrieve the parameters of a workflow.

        Args:
            workflow (str): The workflow for which to retrieve the parameters.

        Returns:
            Dict[str, Dict[str, Any]]:
                A dictionary containing the workflow parameters.

        Raises:
            ValueError: If an error occurs while retrieving the workflow
                parameters.
        """
        descriptor = self.generic_descriptor_from_github(workflow)
        # convert to omero types
        logger.debug(descriptor)
        params_dict = {}
        for param in descriptor.get('inputs', []):
            # filter cytomine parameters
            id_name = param.get('id')
            if not id_name.startswith('cytomine'):
                # skip folder params managed by biomero (bilayers image inputs, output dirs)
                # but keep file-attachment params — they need CLI flags AND OMERO UI input
                if param.get('set-by-server') and not param.get('file-attachment'):
                    continue
                raw_flag = param.get('command-line-flag') or f'--{id_name}'
                workflow_param = {
                    'name': id_name,
                    'default': param.get('default-value'),
                    'type': param['type'],
                    'optional': param['optional'],
                    'cmd_flag': raw_flag.replace("@id", id_name),
                    'description': param['description'],
                    'file_attachment': bool(param.get('file-attachment')),
                    'format': param.get('format') or [],
                }
                params_dict[id_name] = workflow_param
        return params_dict

    def convert_param_type_to_omtype(self,
                                     param_type: str, _default, *args, **kwargs
                                     ) -> Any:
        """
        Convert a generic type to an OMERO type and instantiates it
        with args/kwargs.

        Note that Cytomine has a Python Client, and some conversion methods
        to python types, but nothing particularly worth depending on that
        library for yet. Might be useful in the future perhaps.
        (e.g. https://github.com/Cytomine-ULiege/Cytomine-python-client/
        blob/master/cytomine/cytomine_job.py)

        Args:
            param_type (str): The param type to convert.
            _default: The default value. Required to distinguish between float
                and int.
            *args: Additional positional arguments.
            **kwargs: Additional keyword arguments.

        Returns:
            Any:
                The converted OMERO type class instance
                or None if errors occured.

        """
        class_name = 'String'
        if param_type == 'integer':
            class_name = 'Int'
        elif param_type == 'float':
            class_name = 'Float'
        elif param_type == 'boolean':
            class_name = 'Bool'
        return self.str_to_class("omero.scripts", class_name,
                                 *args, **kwargs)

    def get_or_create_github_session(self):
        # Note, using requests_cache 1.1.1, conditional queries are default:
        # The cached response will still be used until the remote content actually changes
        # Even if the 'expire_after' is triggered. This is built into GitHub, which returns
        # a Etag in the header that only changes when the content (e.g. the descriptor) changes.
        # If you provide this Etag when querying, you will get a 304 ('no change') and it will
        # NOT count towards your Github limits. And requests_cache does that for us now.
        # Not available in Python3.6 though.
        s = requests_cache.CachedSession(backend=self.cache,
                                         urls_expire_after={
                                             # Versioned tree URLs are immutable.
                                             '*/tree/v*': GITHUB_CACHE_VERSIONED_FALLBACK_SECONDS,
                                             # Everything else (unversioned, master, etc.).
                                             '*': GITHUB_CACHE_UNVERSIONED_FALLBACK_SECONDS,
                                         },
                                         cache_control=True,
                                         stale_if_error=True,
                                         )
        # Might have bigger issues, this is related to rate limits on GitHub
        # https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
        # If it stays a problem, we have to add an option to add a GH key to the config
        # E.g. see https://github.com/requests-cache/requests-cache/blob/53134ef0e99d713fed62515dfb7bcfaac5f63f9d/examples/pygithub.py
        # Here you could have an ACCESS_TOKEN.
        # An ACCESS_TOKEN could improve api limits to 5000/h (from 60/h).
        retry_strategy = Retry(
            total=5,               # Maximum number of retries
            # Exponential backoff factor (delay between retries)
            backoff_factor=5,
            # Retry on these HTTP status codes
            status_forcelist=[500, 502, 503, 504, 403, 429],
            allowed_methods=frozenset(['GET'])  # Only retry for GET requests
        )
        s.mount('https://github.com/', HTTPAdapter(max_retries=retry_strategy))
        s.mount('http://github.com/', HTTPAdapter(max_retries=retry_strategy))
        return s

    def get_workflow_command(self,
                             workflow: str,
                             workflow_version: str,
                             input_data: str,
                             email: Optional[str] = None,
                             time: Optional[str] = None,
                             submission_job_name: Optional[str] = None,
                             **kwargs) -> Tuple[str, Dict]:
        """
        Generate the Slurm workflow command and environment variables.

        Args:
            workflow (str): The name of the workflow.
            workflow_version (str): The version of the workflow.
            input_data (str): The name of the input data folder containing
                the input image files.
            email (str, optional): The email address for job notifications.
                Defaults to None, which defaults to what is in the job script.
            time (str, optional): The time limit for the job in the 
                format HH:MM:SS. Defaults to None, which defaults to what 
                is in the job script.
            submission_job_name (str, optional): Slurm job name that
                identifies the submission of a tracked task (see
                ``get_submission_job_name``). Defaults to None, which keeps
                the job name of the job script.
            **kwargs: Additional keyword arguments for the workflow.

        Returns:
            Tuple[str, Dict]:
                A tuple containing the Slurm workflow command and
                the environment variables.

        """
        model_path = self.slurm_model_paths[workflow.lower()]
        job_script = self.slurm_model_jobs[workflow.lower()]
        job_params = list(self.slurm_model_jobs_params[workflow.lower()])

        # grab only the image name, not the group/creator
        image = self.slurm_model_images[workflow.lower()].split("/")[1]

        sbatch_env = {
            "DATA_PATH": f"\"{self.slurm_data_path}/{input_data}\"",
            "IMAGE_PATH": f"\"{self.slurm_images_path}/{model_path}\"",
            "IMAGE_VERSION": f"{workflow_version}",
            "SINGULARITY_IMAGE": f"\"{image}_{workflow_version}.sif\"",
            "SCRIPT_PATH": f"\"{self.slurm_script_path}\"",
        }

        config_use_gpu = self.slurm_model_use_gpu.get(workflow.lower(), False)
        use_gpu_value = kwargs.get("use_gpu")
        if use_gpu_value is None:
            use_gpu = config_use_gpu
        else:
            use_gpu = str(use_gpu_value).lower() in TRUTHY_VALUES

        if self.inject_gpu_flag:
            if use_gpu:
                if self.gpu_partition and not any(
                    p.startswith(" --partition=") for p in job_params
                ):
                    job_params.append(f" --partition={self.gpu_partition}")
                if self.gpu_gres and not any(
                    p.startswith(" --gres=") for p in job_params
                ):
                    job_params.append(f" --gres={self.gpu_gres}")
                if self.gpu_gpus and not any(
                    p.startswith(" --gpus=") for p in job_params
                ):
                    job_params.append(f" --gpus={self.gpu_gpus}")
                if not self.gpu_partition and not self.gpu_gres and not self.gpu_gpus:
                    logger.warning(
                        "Workflow %s requested GPU defaults but no generic gpu_partition, gpu_gres, or gpu_gpus is configured.",
                        workflow,
                    )
                sbatch_env["GPU_FLAG"] = "--nv"
            else:
                sbatch_env["GPU_FLAG"] = ""
        elif config_use_gpu:
            if self.gpu_partition and not any(
                p.startswith(" --partition=") for p in job_params
            ):
                job_params.append(f" --partition={self.gpu_partition}")
            if self.gpu_gres and not any(
                p.startswith(" --gres=") for p in job_params
            ):
                job_params.append(f" --gres={self.gpu_gres}")
            if self.gpu_gpus and not any(
                p.startswith(" --gpus=") for p in job_params
            ):
                job_params.append(f" --gpus={self.gpu_gpus}")
            if not self.gpu_partition and not self.gpu_gres and not self.gpu_gpus:
                logger.warning(
                    "Workflow %s requested GPU defaults but no generic gpu_partition, gpu_gres, or gpu_gpus is configured.",
                    workflow,
                )
        if self.slurm_data_bind_path:
            sbatch_env["APPTAINER_BINDPATH"] = f"\"{self.slurm_data_bind_path}\""
        # Per-workflow and GPU params win; the default partition and the
        # global sbatch params only fill what they did not set.
        job_params = [f" {param}"
                      for param in self.get_job_params(base_params=job_params)]
        workflow_env = self.workflow_params_to_envvars(**kwargs)
        env = {**sbatch_env, **workflow_env}

        email_param = "" if email is None else f" --mail-user={email}"
        time_param = "" if time is None else f" --time={time}"
        job_params.append(time_param)
        job_params.append(email_param)
        if submission_job_name:
            job_params.append(f" --job-name={shlex.quote(submission_job_name)}")
        job_param = "".join(job_params)

        if self.env_file_submission:
            logger.debug(f"Using env file submission for workflow {workflow}: {env}")
            env_file = f"{self.slurm_data_path}/{input_data}/biomero_job_env.sh"
            env_lines = "\n".join(
                f"export {key}={shlex.quote(str(value).strip(chr(34)))}"
                for key, value in env.items()
            )
            write_env_cmd = (
                f"cat > {shlex.quote(env_file)} <<'BIOMERO_ENV'\n"
                f"{env_lines}\n"
                "BIOMERO_ENV\n"
            )
            sbatch_cmd = (
                f"{write_env_cmd}"
                f"sbatch{job_param} --output=omero-%j.log "
                f"\"{self.slurm_script_path}/{job_script}\" {shlex.quote(env_file)}"
            )
            return sbatch_cmd, {}

        sbatch_cmd = (
            f"sbatch{job_param} --output=omero-%j.log "
            f'"{self.slurm_script_path}/{job_script}"'
        )
        return sbatch_cmd, env

    def get_conversion_command(self, data_path: str,
                               config_file: str,
                               source_format: str = 'zarr',
                               target_format: str = 'tiff',
                               submission_job_name: Optional[str] = None
                               ) -> Tuple[str, Dict, str, str]:
        """
        Generate Slurm conversion command and environment variables for data conversion.

        Args:
            data_path (str): Path to the data folder.
            config_file (str): Path to the configuration file.
            source_format (str): Source data format (default is 'zarr').
            target_format (str): Target data format (default is 'tiff').
            submission_job_name (str, optional): Slurm job name that
                identifies the submission of a tracked task (see
                ``get_submission_job_name``). Defaults to ``conversion``.

        Returns:
            Tuple[str, Dict, str, str]:
                A tuple containing the Slurm conversion command and
                the environment variables, followed by the converter image name and version.

        Warning:
            The default implementation only supports conversion from 'zarr' to 'tiff'.
            If using other source or target formats, users must implement and configure
            additional converters themselves.
        """
        if source_format != "zarr" or target_format != "tiff":
            # Warn about unsupported conversion; additional converters can be
            # added outside our knowledge.
            # Checking Slurm's `slurm_converters_path` is skipped for
            # performance reasons.
            logger.warning(
                f"Conversion from {source_format} to {target_format} is not supported by default!")

        chosen_converter = f"convert_{source_format}_to_{target_format}_latest.sif"
        version = None
        if self.converter_images:
            image = self.converter_images[f"{source_format}_to_{target_format}"]
            version, image = self.parse_docker_image_version(image)
            if version:
                chosen_converter = f"convert_{source_format}_to_{target_format}_{version}.sif"
        version = version or "latest"

        logger.info(f"Converting with {chosen_converter}")
        sbatch_env = {
            "DATA_PATH": f"\"{data_path}\"",
            "CONVERSION_PATH": f"\"{self.slurm_converters_path}\"",
            "CONVERTER_IMAGE": chosen_converter,
            "SCRIPT_PATH": f"\"{self.slurm_script_path}\"",
            "CONFIG_FILE": f"\"{config_file}\"",
        }
        if self.slurm_data_bind_path:
            sbatch_env["APPTAINER_BINDPATH"] = f"\"{self.slurm_data_bind_path}\""
        if self.slurm_conversion_partition:
            sbatch_env["CONVERSION_PARTITION"] = f"\"{self.slurm_conversion_partition}\""

        config_path = f'"$PWD/{config_file}"'
        conversion_script = (
            f'"{self.slurm_script_path}/convert_job_array.sh"'
        )
        # The conversion job is always submitted via sbatch, so it honours the
        # same generic sbatch settings as workflow jobs: a partition (its own
        # slurm_conversion_partition, otherwise the generic
        # slurm_default_partition fallback) and any global sbatch params
        # (e.g. --reservation). The conversion-specific partition wins over the
        # generic default, and an explicit partition flag wins over a global one.
        conversion_params = self.get_job_params({
            'partition': self.slurm_conversion_partition})
        conversion_param = ''.join(' ' + param for param in conversion_params)
        job_name = (shlex.quote(submission_job_name)
                    if submission_job_name else 'conversion')
        conversion_cmd = (
            f"sbatch{conversion_param} --job-name={job_name} "
            "--output=omero-%A_%a.log "
            f"--export=ALL,CONFIG_PATH={config_path} "
            f"--array=1-$N {conversion_script}"
        )
        
        if self.env_file_submission:
            logger.debug(f"Using env file submission for conversion with env: {sbatch_env}")
            env_file = f"{data_path}/biomero_job_env.sh"
            env_lines = "\n".join(
                f"export {key}={shlex.quote(str(value).strip(chr(34)))}"
                for key, value in sbatch_env.items()
            )
            write_env_cmd = (
                f"cat > {shlex.quote(env_file)} <<'BIOMERO_ENV'\n"
                f"{env_lines}\n"
                "BIOMERO_ENV\n"
            )
            env_conversion_cmd = (
                f"{write_env_cmd}"
                f"{conversion_cmd} {shlex.quote(env_file)}"
            )
            return env_conversion_cmd, {}, chosen_converter, version

        return conversion_cmd, sbatch_env, chosen_converter, version

    def workflow_params_to_envvars(self, **kwargs) -> Dict:
        """
        Convert workflow parameters to environment variables.

        Args:
            **kwargs: Additional keyword arguments for the workflow.

        Returns:
            Dict: A dictionary containing the environment variables.
        """
        workflow_env = {key.upper(): f'"{value}"' if isinstance(value, str) or "-" in str(value) else f"{value}"
                        for key, value in kwargs.items()}
        logger.debug(workflow_env)
        return workflow_env

    def get_cellpose_command(self, image_version: str,
                             input_data: str,
                             cp_model: str,
                             nuc_channel: int,
                             prob_threshold: float,
                             cell_diameter: float,
                             email: Optional[str] = None,
                             time: Optional[str] = None,
                             use_gpu: bool = True,
                             model: str = "cellpose") -> Tuple[str, Dict]:
        """
        Return the command and environment dictionary to run a CellPose job
        on the Slurm workload manager.
        A specific example of using the generic 'get_workflow_command'.

        Args:
            image_version (str): The version of the Singularity image to use.
            input_data (str): The name of the input data folder on the shared
                file system.
            cp_model (str): The name of the CellPose model to use.
            nuc_channel (int): The index of the nuclear channel.
            prob_threshold (float): The probability threshold for
                nuclei detection.
            cell_diameter (float): The expected cell diameter in pixels.
            email (Optional[str]): The email address to send notifications to.
                Defaults to None.
            time (Optional[str]): The maximum time for the job to run.
                Defaults to None.
            use_gpu (bool): Whether to use GPU for the CellPose job.
                Defaults to True.
            model (str): The name of the folder of the Docker image to use.
                Defaults to "cellpose".

        Returns:
            Tuple[str, dict]:
                A tuple containing the Slurm sbatch command
                and the environment dictionary.
        """
        return self.get_workflow_command(workflow=model,
                                         workflow_version=image_version,
                                         input_data=input_data,
                                         email=email,
                                         time=time,
                                         cp_model=cp_model,
                                         nuc_channel=nuc_channel,
                                         prob_threshold=prob_threshold,
                                         cell_diameter=cell_diameter,
                                         use_gpu=use_gpu)

    def copy_zip_locally(self, local_tmp_storage: str, filename: str
                         ) -> TransferResult:
        """ Copy a zip file from Slurm to the local server.

        Note about (Transfer)Result:

        Unlike similar classes such as invoke.runners.Result or
        fabric.runners.Result
        (which have a concept of “warn and return anyways on failure”)
        this class has no useful truthiness behavior.
        If a file transfer fails, some exception will be raised,
        either an OSError or an error from within Paramiko.

        Args:
            local_tmp_storage (String): Path to store the zip file locally.
            filename (String): Zip filename on Slurm.

        Returns:
            TransferResult: The result of the scp attempt.
        """
        logger.info(f"Copying zip {filename} from\
            Slurm to {local_tmp_storage}")
        return ssh_recovery.atomic_get(
            self, f"{filename}.zip", local_tmp_storage)

    def zip_data_on_slurm_server(self, data_location: str, filename: str,
                                 env: Optional[Dict[str, str]] = None
                                 ) -> Result:
        """Zip the output folder of a job on Slurm

        Args:
            data_location (String): Folder on SLURM with the "data/out"
                subfolder.
            filename (String): Name to give to the zipfile.
            env (Dict[str, str], optional): Optional environment variables to 
                set when running the command. Defaults to None.

        Returns:
            Result: The result of the zip attempt.
        """
        logger.info(f"Zipping {data_location} as {filename} on Slurm")
        archive = posixpath.join(data_location, f"{filename}.zip")
        partial_name = f"{filename}{ARCHIVE_PARTIAL_SUFFIX}"
        partial_archive = posixpath.join(data_location, f"{partial_name}.zip")
        zip_cmd = self.get_zip_command(data_location, partial_name)
        # Build the archive under a temporary name and publish it complete. A
        # repeated request after a lost connection reuses it, unless results
        # changed after it was made.
        create_script = remote_scripts.create_then_publish_script(
            zip_cmd, partial_archive, archive)
        zip_script = remote_scripts.run_once_script(
            create_script, f"{archive}{ARCHIVE_READY_SUFFIX}",
            stale_if_newer=[posixpath.join(data_location, "data/out")],
            published_file=archive,
            reuse_message="Reusing completed result archive")
        return self._run_locked(
            zip_script, f"{archive}{ARCHIVE_LOCK_SUFFIX}",
            f"zip {filename}", env=env)

    def get_zip_command(self, data_location: str, filename: str) -> str:
        """
        Generate a command string for zipping the data on Slurm.

        Args:
            data_location (str): The folder to be zipped.
            filename (str): The name of the zip archive file to extract.
                Without extension.

        Returns:
            str: The command to create the zip file.
        """
        # Lock files of helper jobs never belong in the results archive, with
        # or without remote shallowing.
        if self._uses_infozip():
            return (
                f"cd \"{data_location}/data/out\" && "
                f"{self.slurm_zip_cmd} -r "
                f"\"{data_location}/{filename}.zip\" . "
                f"-x {shlex.quote(LOCK_FILE_PATTERN)}"
            )
        return (
            f"cd \"{data_location}/data/out\" && "
            f"{self.slurm_zip_cmd} a -y \"{data_location}/{filename}.zip\" "
            f"-tzip . {shlex.quote('-xr!' + LOCK_FILE_PATTERN)}"
        )

    def _uses_infozip(self) -> bool:
        """Return whether ``slurm_zip_cmd`` names the Info-ZIP executable."""
        if not self.slurm_zip_cmd:
            # Not configured (a directly constructed client). shlex.split(None)
            # would read standard input before Python 3.12.
            return False
        try:
            executable = shlex.split(self.slurm_zip_cmd)[0]
        except (IndexError, TypeError, ValueError):
            return False
        return posixpath.basename(executable) == "zip"

    @staticmethod
    def _guard_partial_match(unzip_args: str, extract_dir: str,
                             marker_dir: str) -> str:
        """Wrap an Info-ZIP extraction that filters, so only a real one succeeds.

        Info-ZIP exits with 11 when any one filter matched nothing, also when
        the others extracted files (a result without Zarr but with TIFF).
        Exit 11 counts as success only if this run changed files in
        ``extract_dir``: a marker file taken before extraction is compared
        with the change time of what is there (``find -cnewer``, not the
        modification time, which Info-ZIP restores from the archive), so a
        re-run into a non-empty directory cannot pass on the files of an
        earlier run. Any other non-zero exit is a failure.

        The marker is created next to the target (``marker_dir``, same
        filesystem, so the comparison uses the same clock as the extracted
        files) and removed afterwards. This needs ``mktemp`` and a ``find``
        with ``-cnewer`` and ``-print -quit`` (GNU findutils) on the cluster.

        Args:
            unzip_args (str): The complete ``unzip`` command.
            extract_dir (str): The directory it extracts into.
            marker_dir (str): The directory for the marker file; not inside
                ``extract_dir``.

        Returns:
            str: A command whose exit status is the extraction's outcome.
        """
        return (
            f"marker=$(mktemp \"{marker_dir}/.biomero-unzip.XXXXXX\") && "
            f"({unzip_args}; unzip_status=$?; "
            "[ $unzip_status -eq 0 ] || { [ $unzip_status -eq 11 ] && "
            f"[ -n \"$(find \"{extract_dir}\" -mindepth 1 -cnewer "
            "\"$marker\" -print -quit)\" ]; }; "
            "extraction_status=$?; rm -f \"$marker\"; "
            "exit $extraction_status)")

    def _get_infozip_unzip_command(self) -> str:
        """Resolve unzip next to an explicitly pathed Info-ZIP executable."""
        executable = shlex.split(self.slurm_zip_cmd)[0]
        executable_dir = posixpath.dirname(executable)
        unzip_cmd = posixpath.join(executable_dir, "unzip") \
            if executable_dir else "unzip"
        return shlex.quote(unzip_cmd)

    @staticmethod
    def _get_member_filter_args(filter_filetypes: Optional[str]) -> str:
        """Build the archive member filters for 7-Zip and Info-ZIP extraction.

        Each filter is shell-quoted, so the remote shell passes it to the
        archive tool instead of expanding it against the files in its working
        directory. A Zarr filter becomes ``<name>.zarr/*``, so it selects the
        files inside the Zarr directories.

        Args:
            filter_filetypes (Optional[str]): Space-separated member filters,
                or None or empty to extract every member.

        Returns:
            str: The quoted filters, each preceded by a space, or an empty
                string.
        """
        if not filter_filetypes:
            return ""

        patterns = []
        for pattern in shlex.split(filter_filetypes):
            zarr_path = pattern.rstrip("/")
            if zarr_path.endswith(".zarr"):
                pattern = f"{zarr_path}/*"
            if pattern not in patterns:
                patterns.append(pattern)

        # ``*.zarr/*`` also matches OME-Zarr members. Passing both patterns
        # makes Info-ZIP warn that the later, already-consumed pattern did not
        # match and return status 11 despite extracting the data successfully.
        if "*.zarr/*" in patterns and "*.ome.zarr/*" in patterns:
            patterns.remove("*.ome.zarr/*")
        return "".join(f" {shlex.quote(pattern)}" for pattern in patterns)

    def get_logfile_from_slurm(self,
                               slurm_job_id: str,
                               local_tmp_storage: str = "/tmp/",
                               logfile: str = None
                               ) -> Tuple[str, str, TransferResult]:
        """Copy the logfile of the given SLURM job to the local server.

        Note about (Transfer)Result:

        Unlike similar classes such as invoke.runners.Result
        or fabric.runners.Result
        (which have a concept of “warn and return anyways on failure”)
        this class has no useful truthiness behavior.
        If a file transfer fails, some exception will be raised,
        either an OSError or an error from within Paramiko.

        Args:
            slurm_job_id (str): The ID of the SLURM job.
            local_tmp_storage (str, optional): Path to store the logfile 
                locally. Defaults to "/tmp/".
            logfile (str, optional): Path to the logfile on the SLURM server.
                Defaults to None.

        Returns:
            Tuple: directory, full path of the logfile, and TransferResult
        """
        if logfile is None:
            logfile = self._LOGFILE
        logfile = logfile.format(slurm_job_id=slurm_job_id)
        logger.info(f"Copying logfile {logfile} from Slurm\
            to {local_tmp_storage}")
        result = self.get(
            remote=logfile,
            local=local_tmp_storage)
        export_file = local_tmp_storage+logfile
        return local_tmp_storage, export_file, result

    def get_conversion_logfile_from_slurm(self,
                                          slurm_job_id: str,
                                          local_tmp_storage: str = "/tmp/",
                                          logfile: str = None
                                          ) -> Tuple[str, str, Any]:
        """Copy a conversion job's log(s) to local storage as one combined file.

        A conversion is submitted as a Slurm array job with
        ``--output=omero-%A_%a.log``, so it produces one log per array task
        (``omero-<jobid>_1.log``, ``omero-<jobid>_2.log``, ...). This reads all
        matching logs on the Slurm side and writes a single combined log file
        locally, so it can be attached to OMERO exactly like a workflow log --
        including when the conversion failed and the logs are the only clue.

        Unlike :meth:`get_logfile_from_slurm` (which sftp-copies a single named
        file) this resolves the array glob via ``cat`` and tolerates the case
        where no log files exist (writes an empty file rather than erroring).

        Args:
            slurm_job_id (str): The ID of the conversion (array) Slurm job.
            local_tmp_storage (str, optional): Local directory to write the
                combined log to. Defaults to "/tmp/".
            logfile (str, optional): Explicit log glob to read (e.g.
                ``SlurmJob.log_file``). Defaults to the converter glob
                ``omero-<jobid>_*.log``.

        Returns:
            Tuple[str, str, Any]: local directory, combined log file path, and
                the raw ``cat`` Result.
        """
        if logfile is None:
            logfile = self._CONVERTER_LOGFILE.format(
                slurm_job_id=slurm_job_id).replace('"', '')
        # cat all matching array-task logs; tolerate none existing so this
        # never raises while trying to surface a failure log.
        cat_cmd = f"cat {logfile} 2>/dev/null || true"
        result = self.run(cat_cmd)
        export_file = os.path.join(
            local_tmp_storage, self._LOGFILE.format(slurm_job_id=slurm_job_id))
        content = result.stdout if result and getattr(
            result, "stdout", None) else ""
        with open(export_file, "w") as f:
            f.write(content)
        return local_tmp_storage, export_file, result

    def get_unzip_command(self, zipfile: str,
                          filter_filetypes: str = DEFAULT_INPUT_FILTER
                          ) -> str:
        """
        Generate a command string for unzipping a data archive and creating
        required directories for Slurm jobs.

        Args:
            zipfile (str): The name of the zip archive file to extract.
                Without extension.
            filter_filetypes (str, optional): A space-separated string
                containing the file extensions to extract from the zip file.
                Defaults to ``DEFAULT_INPUT_FILTER``
                ("*.zarr *.ome.zarr *.tiff *.tif").
                Setting this argument to `None` will omit the file
                filter and extract all files.

        Returns:
            str:
                The command to extract the specified
                filetypes from the zip file.
        """
        if self._uses_infozip():
            unzip_cmd = self._get_infozip_unzip_command()
            filter_args = self._get_member_filter_args(filter_filetypes)
            extract_dir = f"{self.slurm_data_path}/{zipfile}/data/in"
            marker_dir = f"{self.slurm_data_path}/{zipfile}/data"
            unzip_args = (
                f"{unzip_cmd} -o"
                f" \"{self.slurm_data_path}/{zipfile}.zip\""
                f"{filter_args}"
                f" -d \"{extract_dir}\"")
            return (
                f"mkdir -p \"{self.slurm_data_path}/{zipfile}\""
                f" \"{self.slurm_data_path}/{zipfile}/data\""
                f" \"{extract_dir}\""
                f" \"{self.slurm_data_path}/{zipfile}/data/out\""
                f" \"{self.slurm_data_path}/{zipfile}/data/gt\";"
                f" {self._guard_partial_match(unzip_args, extract_dir, marker_dir) if filter_args else unzip_args}"
            )
        unzip_cmd = (
            f"mkdir -p \"{self.slurm_data_path}/{zipfile}\""
            f" \"{self.slurm_data_path}/{zipfile}/data\""
            f" \"{self.slurm_data_path}/{zipfile}/data/in\""
            f" \"{self.slurm_data_path}/{zipfile}/data/out\""
            f" \"{self.slurm_data_path}/{zipfile}/data/gt\";"
            f" {self.slurm_zip_cmd} x -y"
            f" -o\"{self.slurm_data_path}/{zipfile}/data/in\""
            f" \"{self.slurm_data_path}/{zipfile}.zip\""
            f"{self._get_member_filter_args(filter_filetypes)}"
        )

        return unzip_cmd

    def get_image_versions_and_data_files(self, model: str
                                          ) -> Tuple[List[str], List[str]]:
        """
        Retrieve the available image versions and input data files for a
        given model.

        Args:
            model (str): The name of the model to query for.

        Returns:
            Tuple[List[str], List[str]]:
                A tuple containing two lists:
                - The first list includes the available image versions, 
                    sorted in descending order.
                - The second list includes the available data files.

        Raises:
            ValueError: If the provided model is not found in the
                SlurmClient's known model paths.
        """
        image_path = self.slurm_model_paths.get(model)
        if not image_path:
            raise ValueError(
                f"No path known for provided model {model}, \
                    in {self.slurm_model_paths}")
        cmdlist = [
            self._VERSION_CMD.format(slurm_images_path=self.slurm_images_path,
                                     image_path=image_path),
            self._DATA_CMD.format(slurm_data_path=self.slurm_data_path)]
        # split responses per command
        response_list = self.run_commands_split_out(cmdlist)
        # split lines further into sublists
        response_list = [
            [line.strip() for line in response.splitlines() if line.strip()]
            for response in response_list
        ]
        response_list[0] = sorted(response_list[0], reverse=True)
        return response_list[0], response_list[1]

    def get_all_image_versions_and_data_files(self
                                              ) -> Tuple[Dict[str, List[str]],
                                                         List[str]]:
        """Retrieve all available image versions and data files from
        the Slurm cluster.

        Returns:
           Tuple[Dict[str, List[str]], List[str]]:
                A tuple containing:
                - A dictionary mapping models to available versions.
                - A list of available input data folders.
        """
        resultdict = {}
        cmdlist = []

        for path in self.slurm_model_paths.values():
            pathcmd = self._VERSION_CMD.format(
                slurm_images_path=self.slurm_images_path,
                image_path=path)
            cmdlist.append(pathcmd)

        # Add data path too
        cmdlist.append(self._DATA_CMD.format(
            slurm_data_path=self.slurm_data_path))

        # Split responses per command
        response_list = self.run_commands_split_out(cmdlist)

        # Split lines further into sublists
        response_list = [
            [line.strip() for line in response.splitlines() if line.strip()]
            for response in response_list
        ]

        for i, k in enumerate(self.slurm_model_paths):
            # Return highest version first
            resultdict[k] = sorted(response_list[i], reverse=True)

        return resultdict, response_list[-1]
