# -*- coding: utf-8 -*-
# Copyright 2024 Torec Luik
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
"""This module defines constants for use with BIOMERO (scripts)"""

import re
import warnings
from uuid import UUID

# Values that switch a boolean environment setting on (compared lowercase).
TRUTHY_VALUES = ("true", "1", "yes", "y", "on")

IMAGE_EXPORT_SCRIPT = "_SLURM_Image_Transfer.py"
IMAGE_IMPORT_SCRIPT = "SLURM_Get_Results.py"
CONVERSION_SCRIPT = "SLURM_Remote_Conversion.py"
FILE_TRANSFER_SCRIPT = "_SLURM_File_Transfer.py"
RUN_WF_SCRIPT = "SLURM_Run_Workflow.py"
RUN_WF_BATCHED_SCRIPT = "SLURM_Run_Workflow_Batched.py"
LABELS_TO_ROIS_SCRIPT = "Labels2Rois.py"
IMPORT_RESULTS_SCRIPT = "SLURM_Import_Results.py"
# Script that records a cancel request for a workflow, for people who run it
# themselves (params in ``cancel_workflow`` below). Components do
# not launch it: callers that act for a user, this script included, must use
# ``WorkflowTracker.request_workflow_cancel_for_user``.
CANCEL_WORKFLOW_SCRIPT = "SLURM_Cancel_Workflow.py"
# Longest reason a user may give with a cancel request. Callers check user
# input against it; ``request_workflow_cancel_for_user`` refuses longer ones.
CANCEL_REASON_MAX_LENGTH = 200
# Name of the workflow task that records one remote shallower (helper) run.
REMOTE_SHALLOWER_TASK_NAME = "_SLURM_Remote_Shallower"

# Detached runs: a workflow script queues a run for a supervisor by recording a
# "launcher" task. Only a task of a launching script that carries the marker
# key in its params is a launcher; the batched script, for instance, also adds
# one ordinary task per batch under the launching script's name. The other
# params a launcher carries are named in ``launcher_params`` below.
LAUNCHER_MARKER = "_biomero_detached_launcher"
LAUNCHER_TASK_NAMES = (RUN_WF_SCRIPT, RUN_WF_BATCHED_SCRIPT)
# How long a supervisor's claim on a launcher task stays valid without being
# renewed. After that, another supervisor may take the run over.
LAUNCHER_CLAIM_LEASE_SECONDS = 300
# Status that 2.9 betas wrote on a launcher task to mark it as claimed. It is
# no longer written (a claim is its own event), but may exist in stored events.
LEGACY_CLAIMED_STATUS = "CLAIMED"

# Progress shown in the workflow progress view for each phase of a workflow.
PROGRESS_STARTED = "0%"
PROGRESS_TRANSFERRING = "5%"
PROGRESS_CONVERTING = "25%"
PROGRESS_RUNNING = "50%"
PROGRESS_RETRIEVING = "90%"
PROGRESS_POSTPROCESSING = "95%"
PROGRESS_DONE = "100%"

# Prefixes (lowercase) of the tasks BIOMERO itself adds around the user's
# workflow task. The conversion tasks are named convert_<from>_to_<to>.
CONVERT_TASK_PREFIX = "convert_"
INFRASTRUCTURE_TASK_PREFIXES = ("_slurm_", "slurm_", CONVERT_TASK_PREFIX)

# Status and task-name placeholders of the views.
TASK_STATUS_CREATED = "CREATED"
TASK_STATUS_UNKNOWN = "UNKNOWN"
UNKNOWN_TASK_NAME = "unknown"

# Cluster status (reachability, installed workflow versions and queue load),
# checked by the worker every ``cluster_status_interval`` seconds and stored
# in the tracking database. Its history is kept this many days by default.
CLUSTER_STATUS_RETENTION_DAYS_DEFAULT = 30
# A stored status older than this many intervals is stale: the worker has
# stopped checking, so readers fall back to their own check.
CLUSTER_STATUS_STALE_INTERVALS = 3
# A request to check again is ignored when the stored status is younger than
# this, so a refresh button cannot make the worker hammer the cluster.
CLUSTER_STATUS_REFRESH_MIN_AGE_SECONDS = 10

# Attempts of an operation that hit a database conflict (see
# biomero.database.retry_on_database_conflict).
DATABASE_CONFLICT_MAX_RETRIES = 3
# Attempts for the operations that must not give up early (committing the
# event store; also the default of retry_on_database_conflict).
DATABASE_CONFLICT_DEFAULT_RETRIES = 10
# Attempts of a read (the cancel and claim checks of a workflow) that hit a
# database error. A read is safe to repeat, so it keeps trying through a
# short database restart: about 16 seconds with the backoff.
DATABASE_READ_MAX_RETRIES = 8

# Metadata maintenance requests (see biomero.maintenance).
MAINTENANCE_SCAN_PAGE_SIZE = 100
MAINTENANCE_RECENT_REQUESTS = 5

# ------------------------------------------------------------
# Shared constants used across multiple scripts
# ------------------------------------------------------------

# Shared parameter names
CLEANUP = "Cleanup?"


# ------------------------------------------------------------
# SSH recovery and durable remote operations (biomero core)
# ------------------------------------------------------------

# Seconds an interrupted SSH operation is retried; 0 means no retries.
DEFAULT_SSH_RECOVERY_TIMEOUT = 900
# Upper bound for a native connect/read detection limit, so that a silent
# stall returns control long before the recovery window ends.
SSH_DETECTION_LIMIT_SECONDS = 30
# Exponential backoff between attempts, doubling from the first to the cap.
SSH_RETRY_INITIAL_DELAY_SECONDS = 1
SSH_RETRY_MAX_DELAY_SECONDS = 30
# Fraction of the delay added as random jitter so clients do not retry in
# lock step after a shared outage.
SSH_RETRY_JITTER_FRACTION = 0.25
# How often caller heartbeats run while waiting between attempts.
SSH_HEARTBEAT_INTERVAL_SECONDS = 10
# Connection-stage timeouts and TCP keepalive applied when connecting.
SSH_CONNECT_TIMEOUT_SECONDS = 10
SSH_BANNER_TIMEOUT_SECONDS = 30
SSH_AUTH_TIMEOUT_SECONDS = 30
SSH_KEEPALIVE_SECONDS = 15
TCP_KEEPALIVE_IDLE_SECONDS = 30
TCP_KEEPALIVE_INTERVAL_SECONDS = 10
TCP_KEEPALIVE_PROBES = 3
TCP_USER_TIMEOUT_MILLISECONDS = 30000

# Lock command template: ``{wait_seconds}``, ``{busy_exit_code}`` and
# ``{lock_file}`` are filled in; the script to run is appended to the result.
# Overridable through ``slurm_lock_cmd`` / ``BIOMERO_SLURM_LOCK_CMD``.
DEFAULT_SLURM_LOCK_CMD = "flock -w {wait_seconds} -E {busy_exit_code} {lock_file}"
LOCK_WAIT_SECONDS = 5
# Remote exit codes that carry meaning for the recovery protocol. They sit
# outside the ranges that sbatch, flock, zip and 7z use for their own errors.
REMOTE_BUSY_EXIT_CODE = 200
SUBMISSION_REJECTED_EXIT_CODE = 201
# The shell's answer when a command, such as the lock command, is not found.
COMMAND_NOT_FOUND_EXIT_CODE = 127

# Remote marker and receipt files, all next to the data they describe.
SUBMISSION_STATE_DIRECTORY = ".biomero-recovery"
SUBMISSION_JOB_NAME_PREFIX = "biomero-"
UNPACKED_MARKER_SUFFIX = ".biomero-unpacked"
ARCHIVE_READY_SUFFIX = ".biomero-ready"
ARCHIVE_PARTIAL_SUFFIX = ".biomero-partial"
ARCHIVE_LOCK_SUFFIX = ".biomero-lock"
# Files that helper jobs create next to results for locking; never archived.
LOCK_FILE_PATTERN = f"*{ARCHIVE_LOCK_SUFFIX}"
SCRIPT_UPDATE_LOCK_SUFFIX = ".biomero-update.lock"
# Seconds a caller waits for the lock on the canonical shallower manifest.
MANIFEST_LOCK_WAIT_SECONDS = 30
TRANSFER_PARTIAL_SUFFIX = ".biomero-partial"


class slurm_env:
    BIOMERO_SSH_RECOVERY_TIMEOUT = "BIOMERO_SSH_RECOVERY_TIMEOUT"
    BIOMERO_REMOTE_SHALLOW_ZARR = "BIOMERO_REMOTE_SHALLOW_ZARR"
    BIOMERO_REMOTE_SHALLOWER_WORKERS = "BIOMERO_REMOTE_SHALLOWER_WORKERS"
    BIOMERO_REMOTE_SHALLOWER_PARTITION = "BIOMERO_REMOTE_SHALLOWER_PARTITION"
    BIOMERO_REMOTE_SHALLOWER_MEM = "BIOMERO_REMOTE_SHALLOWER_MEM"
    BIOMERO_REMOTE_SHALLOWER_TIME = "BIOMERO_REMOTE_SHALLOWER_TIME"

    BIOMERO_SLURM_CONFIG_FILE = "BIOMERO_SLURM_CONFIG_FILE"
    BIOMERO_DETACHED_WORKFLOWS = "BIOMERO_DETACHED_WORKFLOWS"
    BIOMERO_MAX_ACTIVE_WORKFLOWS = "BIOMERO_MAX_ACTIVE_WORKFLOWS"
    BIOMERO_SUPERVISOR_POLL_SECONDS = "BIOMERO_SUPERVISOR_POLL_SECONDS"
    BIOMERO_SUPERVISOR_STARTUP_GRACE_SECONDS = (
        "BIOMERO_SUPERVISOR_STARTUP_GRACE_SECONDS"
    )
    BIOMERO_SHALLOW_ZARR = "BIOMERO_SHALLOW_ZARR"
    PROCESSED_DATA_FOLDER = "PROCESSED_DATA_FOLDER"
    SQLALCHEMY_URL = "SQLALCHEMY_URL"
    BIOMERO_SACCT_START_TIME = "BIOMERO_SACCT_START_TIME"
    BIOMERO_SACCT_START_DAYS_AGO = "BIOMERO_SACCT_START_DAYS_AGO"
    BIOMERO_ENV_FILE_SUBMISSION = "BIOMERO_ENV_FILE_SUBMISSION"
    BIOMERO_INJECT_GPU_FLAG = "BIOMERO_INJECT_GPU_FLAG"
    BIOMERO_GPU_PARTITION = "BIOMERO_GPU_PARTITION"
    BIOMERO_GPU_GRES = "BIOMERO_GPU_GRES"
    BIOMERO_GPU_GPUS = "BIOMERO_GPU_GPUS"
    BIOMERO_DEFAULT_PARTITION = "BIOMERO_DEFAULT_PARTITION"
    BIOMERO_SLURM_ZIP_CMD = "BIOMERO_SLURM_ZIP_CMD"
    BIOMERO_SLURM_LOCK_CMD = "BIOMERO_SLURM_LOCK_CMD"
    BIOMERO_IMAGE_PULL_VIA_SBATCH = "BIOMERO_IMAGE_PULL_VIA_SBATCH"
    BIOMERO_PULL_CPUS = "BIOMERO_PULL_CPUS"
    BIOMERO_PULL_MEM = "BIOMERO_PULL_MEM"
    BIOMERO_PULL_TIME = "BIOMERO_PULL_TIME"
    BIOMERO_PULL_CONCURRENCY = "BIOMERO_PULL_CONCURRENCY"
    BIOMERO_PULL_PARTITION = "BIOMERO_PULL_PARTITION"
    BIOMERO_APPTAINER_TMPDIR = "BIOMERO_APPTAINER_TMPDIR"
    BIOMERO_APPTAINER_CACHEDIR = "BIOMERO_APPTAINER_CACHEDIR"
    BIOMERO_ANALYTICS_REBUILD_START_TIME = "BIOMERO_ANALYTICS_REBUILD_START_TIME"
    BIOMERO_ANALYTICS_REBUILD_DAYS_AGO = "BIOMERO_ANALYTICS_REBUILD_DAYS_AGO"
    BIOMERO_CLUSTER_STATUS_INTERVAL = "BIOMERO_CLUSTER_STATUS_INTERVAL"
    BIOMERO_CLUSTER_STATUS_RETENTION_DAYS = (
        "BIOMERO_CLUSTER_STATUS_RETENTION_DAYS"
    )
    GPU_PARTITION = "GPU_PARTITION"
    GPU_GRES = "GPU_GRES"
    GPU_GPUS = "GPU_GPUS"


class launcher_params:
    """Names of the params a detached launcher task carries besides its inputs.

    The workflow scripts (``register_detached_launcher`` in
    SLURM_Run_Workflow.py and ``register_detached_batches`` in
    SLURM_Run_Workflow_Batched.py) write them into the params of the launcher
    task; the detached supervisor (the NL-BIOMERO processor) and the scripts'
    pipeline read them back. The params are stored in the event store, so the
    string values are a persisted contract and must not change.
    """

    # Names of the workflows the user chose to run.
    WORKFLOWS = "workflows"
    # Resolved output options, as {option name: selected}.
    SELECTED_OUTPUT = "selected_output"
    # ID of the OMERO group the run belongs to.
    GROUP = "group"
    # Batched runs only: the item IDs of each batch.
    BATCHES = "batches"
    # Batched runs only: the inputs each batch child starts from.
    BASE_INPUTS = "base_inputs"
    # Batched runs only: the data type of the items after batching.
    EFFECTIVE_TYPE = "effective_type"
    # Resolved output choices (e.g. original_pixels_not_required). The
    # launcher carries them and SLURM_Run_Workflow.py records the same key on
    # the Slurm task, which SLURM_Import_Results.py reads.
    OUTPUT_SETTINGS = "output_settings"


class conversion:
    # ------------------------------------------------------------
    # SLURM_Remote_Conversion script constants
    # ------------------------------------------------------------
    INPUT_DATA = "Input data"
    SOURCE_FORMAT = "Source format"
    TARGET_FORMAT = "Target format"
    PARENT_WORKFLOW_ID = "Parent_Workflow_ID"


class workflow_batched:
    # ------------------------------------------------------------
    # SLURM_Run_Workflow_Batched script constants
    # ------------------------------------------------------------
    BATCH_SIZE = "Batch_Size"


class file_output_targets:
    """Destination modes for individual non-image workflow outputs."""

    # Missing values from older clients preserve the historical behavior.
    LEGACY = "legacy_input_container"
    AUTO = "auto"
    RESULT_DESTINATION = "result_destination"
    INPUT_CONTAINER = "input_container"
    INPUT_PARENT = "input_parent"
    USER_VALUES = (
        AUTO,
        RESULT_DESTINATION,
        INPUT_CONTAINER,
        INPUT_PARENT,
    )


class workflow:
    # ------------------------------------------------------------
    # SLURM_Run_Workflow script constants
    # ------------------------------------------------------------
    EMAIL = "E-mail"
    SELECT_IMPORT = "Select how to import your results (one or more)"
    OUTPUT_RENAME = "3c) Rename the imported images"
    OUTPUT_PARENT = "1) Zip attachment to parent"
    OUTPUT_ATTACH = "2) Attach to original images"
    OUTPUT_NEW_DATASET = "3a) Import into NEW Dataset"
    OUTPUT_NEW_SCREEN = "3a) Import into NEW Screen"
    OUTPUT_DUPLICATES = "3b) Allow duplicate dataset (name)?"
    OUTPUT_CSV_TABLE = "4) Upload result CSVs as OMERO tables"
    OUTPUT_ATTACH_FILE_OUTPUTS = "5) Attach individual non-image output files"
    OUTPUT_ATTACH_FILE_OUTPUTS_TARGET = "5a) File annotation destination"
    OUTPUT_CREATE_ROIS = "6a) Create ROIs from label images"
    ROI_LABEL_PATTERN = "6b) Label image pattern"
    ROI_SHAPE = "6c) ROI shape"
    ROI_DELETE_LABEL_IMAGES = "6d) Delete label images after ROI creation"
    ROI_CLEAR_EXISTING = "6e) Clear existing ROIs on original images"
    ROI_CLEAR_FILTER = "6f) Clear existing ROI name filter"
    ROI_COLOR = "6g) ROI color override"
    NO = "--NO THANK YOU--"
    USE_ZARR_FORMAT = "Use_ZARR_Format"
    SKIP_ORIGINAL_PIXEL_COMPARISON = "Skip_Original_Pixel_Comparison"


class results:
    # ------------------------------------------------------------
    # SLURM_Get_Results script constants
    # ------------------------------------------------------------
    OUTPUT_SLURM_JOB_ID = "SLURM Job Id"
    OUTPUT_COMPLETED_JOB = "Completed Job"
    WORKFLOW_UUID = "workflow_uuid"
    TASK_ID = "Task_ID"
    OUTPUT_ATTACH_PROJECT = "Output - Attach as zip to project?"
    OUTPUT_ATTACH_PROJECT_ID = "Project"
    OUTPUT_ATTACH_DATASET = "Output - Attach as zip to dataset?"
    OUTPUT_ATTACH_DATASET_ID = "Dataset_Attach"
    OUTPUT_ATTACH_PLATE = "Output - Attach as zip to plate?"
    OUTPUT_ATTACH_PLATE_ID = "Plate"
    OUTPUT_ATTACH_OG_IMAGES = "Output - Add as attachment to original images"
    OUTPUT_ATTACH_NEW_DATASET = "Output - Add as new images in NEW dataset"
    OUTPUT_ATTACH_NEW_DATASET_NAME = "New Dataset"
    OUTPUT_ATTACH_NEW_DATASET_DUPLICATE = "Allow duplicate?"
    OUTPUT_ATTACH_NEW_DATASET_RENAME = "Rename imported files?"
    OUTPUT_ATTACH_NEW_DATASET_RENAME_NAME = "Rename"
    OUTPUT_ATTACH_NEW_SCREEN = "Output - Add as new images in NEW screen"
    OUTPUT_ATTACH_NEW_SCREEN_NAME = "New Screen"
    OUTPUT_ATTACH_NEW_SCREEN_DUPLICATE = "Allow duplicate screen name?"
    OUTPUT_ATTACH_NEW_DATASET_ID = "Dataset_ID"
    OUTPUT_ATTACH_NEW_SCREEN_ID = "Screen_ID"
    OUTPUT_ATTACH_NEW_SCREEN_RENAME = "Rename imported screen files?"
    OUTPUT_ATTACH_NEW_SCREEN_RENAME_NAME = "Screen Rename"
    OUTPUT_ATTACH_TABLE = "Output - Add csv files as OMERO.table"
    OUTPUT_ATTACH_TABLE_DATASET = "Attach table to dataset"
    OUTPUT_ATTACH_TABLE_DATASET_ID = "Dataset for table"
    OUTPUT_ATTACH_TABLE_PLATE = "Attach table to plate"
    OUTPUT_ATTACH_TABLE_PLATE_ID = "Plate for table"
    OUTPUT_ATTACH_FILE_OUTPUTS_DATASET = "Attach file outputs to dataset"
    OUTPUT_ATTACH_FILE_OUTPUTS_DATASET_ID = "Dataset for file outputs"
    OUTPUT_ATTACH_FILE_OUTPUTS_PLATE = "Attach file outputs to plate"
    OUTPUT_ATTACH_FILE_OUTPUTS_PLATE_ID = "Plate for file outputs"
    IMPORT_LABEL_ZARRS = "Import_Label_Zarrs"
    IMPORT_ONLY_LABELS = "Import_Only_Labels"
    IMPORT_PLATE_LABEL_PREVIEW = "Import_Plate_Label_Preview"
    PLATE_LABEL_PREVIEW_NAME = "Plate_Label_Preview_Name"
    TEST_WRITE_PERMISSIONS_ONLY = "Test_Write_Permissions_Only"
    WORKFLOW_UUID_OUTPUT = "Workflow_UUID"
    # Names of the outputs that one script sets and another script reads
    # (SLURM_Run_Workflow.py reads those of the transfer and result scripts and
    # forwards some). They are a contract between the scripts: a producer and a
    # reader must use the same string, so scripts take them from here instead
    # of defining their own copy.
    MESSAGE_OUTPUT = "Message"
    URL_OUTPUT = "URL"
    FILE_ANNOTATION_OUTPUT = "File_Annotation"
    RESULTS_PATH_OUTPUT = "Results_Path"
    CANONICAL_INPUTS_OUTPUT = "Canonical_Inputs"
    OUTPUT_ATTACH_FILE_OUTPUTS = "Output - Attach non-image output files as annotations"
    OUTPUT_ATTACH_FILE_OUTPUTS_TARGET = "File output destination"
    OUTPUT_CREATE_ROIS = "Create_ROIs"
    ROI_LABEL_PATTERN = "ROI_Label_Pattern"
    ROI_SHAPE = "ROI_Shape"
    ROI_DELETE_LABEL_IMAGES = "ROI_Delete_Label_Images"
    ROI_NAME_PREFIX = "ROI_Name_Prefix"
    ROI_CLEAR_EXISTING = "ROI_Clear_Existing"
    ROI_CLEAR_FILTER = "ROI_Clear_Filter"
    ROI_COLOR = "ROI_Color"
    ROI_TARGET_IMAGE_IDS = "ROI_Target_Image_IDs"
    # Guaranteed container the SLURM job log is force-linked to when no richer
    # attachment target was resolved, so the log is always findable in OMERO
    # (unlinked annotations are effectively invisible to users). Forwarded by
    # SLURM_Run_Workflow as a "DataType:id" string (e.g. "Plate:123" or
    # "Dataset:45"); the import scripts also derive this from the workflow's
    # input objects when the parameter is absent (standalone manual runs).
    LOG_FALLBACK_TARGET = "Log_Fallback_Target"


class transfer:
    # ------------------------------------------------------------
    # SLURM_Image_Transfer script constants
    # ------------------------------------------------------------
    DATA_TYPE = "Data_Type"
    DATA_TYPE_DATASET = 'Dataset'
    DATA_TYPE_IMAGE = 'Image'
    DATA_TYPE_PLATE = 'Plate'
    DATA_TYPE_PROJECT = 'Project'
    DATA_TYPE_SCREEN = 'Screen'
    IDS = "IDs"
    SETTINGS = "Image settings (Required)"
    CHANNELS = "Export_Individual_Channels"
    CHANNELS_GREY = "Individual_Channels_Grey"
    CHANNELS_NAMES = "Channel_Names"
    MERGED = "Export_Merged_Image"
    Z = "Choose_Z_Section"
    Z_DEFAULT = 'Default-Z (last-viewed)'
    Z_ALL = 'ALL Z planes'
    Z_MAXPROJ = 'Max projection'
    Z_OTHER = 'Other (see below)'
    Z_IDX = "OR_specify_Z_index"
    Z_IDX_START = "OR_specify_Z_start_AND..."
    Z_IDX_END = "...specify_Z_end"
    T = "Choose_T_Section"
    T_DEFAULT = 'Default-T (last-viewed)'
    T_ALL = 'ALL T planes'
    T_OTHER = 'Other (see below)'
    T_IDX = "OR_specify_T_index"
    T_IDX_START = "OR_specify_T_start_AND..."
    T_IDX_END = "...specify_T_end"
    ZOOM = "Zoom"
    ZOOM_25 = "25%"
    ZOOM_50 = "50%"
    ZOOM_100 = "100%"
    ZOOM_200 = "200%"
    ZOOM_300 = "300%"
    ZOOM_400 = "400%"
    FORMAT = "Format"
    FORMAT_TIFF = 'TIFF'
    FORMAT_OMETIFF = 'OME-TIFF'
    FORMAT_OMEZARR = 'OME-ZARR'
    OME_VERSION = "OME-Zarr_version"
    RECONSTRUCT_SHALLOW_ZARR = "Reconstruct_Shallow_Zarr"
    OME_ZARR_VERSION_0_4 = '0.4'
    OME_ZARR_VERSION_0_5 = '0.5'
    OME_ZARR_VERSION_0_6 = '0.6'
    OME_ZARR_VERSION_1_0 = '1.0'
    FOLDER = "Folder_Name"
    FOLDER_DEFAULT = 'SLURM_IMAGES_'


class file_transfer:
    # ------------------------------------------------------------
    # _SLURM_File_Transfer script constants
    # ------------------------------------------------------------
    FILE_ANNOTATION_ID = "Annotation_ID"
    PARAM_SLOT = "Param_Slot"
    FOLDER = "Folder_Name"
    FORMAT = "Allowed_Formats"
    # Output: absolute Slurm path of the transferred file. Set by
    # _SLURM_File_Transfer.py, read by SLURM_Run_Workflow.py.
    SLURM_PATH_OUTPUT = "Slurm_Path"


class metadata_keys:
    """Keys of the OMERO map annotations that describe a workflow run.

    Core writes them (``biomero.metadata_views``) and so do the scripts that
    import results (SLURM_Get_Results.py, SLURM_Import_Results.py,
    SLURM_Init_environment.py); the scripts and OMERO.biomero read them back
    to find a workflow's annotations. They are stored in OMERO, so the
    string values must not change.
    """

    WORKFLOW_ID = "Workflow_ID"
    JOB_ID = "Job_ID"
    TASK_ID = "Task_ID"
    # Written by SLURM_Run_Workflow_Batched.py on the batch supervisor's
    # annotation (namespace biomero/workflow/batch); read by OMERO.biomero.
    BATCH_SUPERVISOR_WORKFLOW_ID = "Batch_Supervisor_Workflow_ID"


class cancel_workflow:
    """Params of the cancel script (``CANCEL_WORKFLOW_SCRIPT``).

    SLURM_Cancel_Workflow.py declares them, for whoever runs the script. Its
    ``Message`` output is ``results.MESSAGE_OUTPUT``.
    """

    # UUID of the workflow to cancel. Same string as
    # ``metadata_keys.WORKFLOW_ID``, but a different contract: that one is an
    # annotation key, this one a script parameter.
    WORKFLOW_ID = "Workflow_ID"
    # Optional text recorded as the reason the workflow failed; at most
    # ``CANCEL_REASON_MAX_LENGTH`` characters.
    REASON = "Reason"


class queue_load:
    """Keys of the queue load in the stored cluster status.

    The worker stores ``slurm_client.QueueLoad.as_dict()`` in the cluster
    status record and OMERO.biomero reads it by these keys: ``CPU`` and
    ``GPU`` hold the fields of a ``PartitionLoad`` (or null when no partition
    is known), ``GRES`` a list with the fields of a ``GresLoad`` per type.
    """

    CPU = "cpu"
    GPU = "gpu"
    GRES = "gres"


class cancel_outcome:
    """What ``WorkflowTracker.request_workflow_cancel_for_user`` decided.

    Callers map them to their answer (for example an HTTP status or a script
    message), so the string values must not change.
    """

    # The cancel request was recorded now.
    REQUESTED = "requested"
    # A cancel was requested before; nothing new recorded.
    ALREADY_REQUESTED = "already_requested"
    # The workflow already ended; nothing to cancel.
    FINISHED = "finished"
    # The requester is not the workflow's user and may not cancel for others.
    NOT_ALLOWED = "not_allowed"
    # No workflow has this ID.
    NOT_FOUND = "not_found"


class workflow_status:
    INITIALIZING = "INITIALIZING"
    TRANSFERRING = "TRANSFERRING"
    CONVERTING = "CONVERTING"
    RETRIEVING = "RETRIEVING"
    IMPORTING = "IMPORTING"
    IMPORTED = "IMPORTED"
    POSTPROCESSING = "POSTPROCESSING"
    DONE = "DONE"
    FAILED = "FAILED"
    RUNNING = "RUNNING"
    JOB_STATUS = "JOB_"
    # A cancel was requested and the run has not stopped yet.
    CANCELLING = "CANCELLING"
    # The run failed after a cancel was requested: it stopped because of it.
    CANCELLED = "CANCELLED"
    # A workflow in one of these states does not run again.
    FINAL = (DONE, FAILED, CANCELLED)


class metadata_refresh_status:
    """Lifecycle states of a metadata maintenance request."""
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    ACTIVE = (QUEUED, RUNNING)


class schema_formats:
    # ------------------------------------------------------------
    # Workflow descriptor schema format identifiers
    # ------------------------------------------------------------
    BIAFLOWS = "BIAFLOWS"  # cytomine-0.1 format
    CYTOMINE = "cytomine-0.1"  # legacy name
    BIOMERO_SCHEMA = "biomero-schema"  # new Pydantic format
    BILAYERS = "BILAYERS"
    CWL = "CWL"  # Common Workflow Language
    OPENAPI = "OpenAPI"  # OpenAPI format


# ------------------------------------------------------------
# Deprecated: workflow ROI colour (moved to biomero-scripts)
# ------------------------------------------------------------

# The colour of a workflow's ROIs is decided by SLURM_Run_Workflow.py in
# biomero-scripts. These names shipped in stable releases (2.8.x), so they stay
# available, with a DeprecationWarning, until the scripts release that no
# longer uses them is out; then they will be removed.
_BLUEPRINT_COLOR_SCHEME = (
    "#147EB3",  # cerulean3
    "#29A634",  # forest3
    "#D1980B",  # gold3
    "#D33D17",  # vermilion3
    "#9D3F9D",  # violet3
    "#00A396",  # turquoise3
    "#DB2C6F",  # rose3
    "#8EB125",  # lime3
    "#946638",  # sepia3
    "#7961DB",  # indigo3
)


def _resolve_workflow_color(color_override, workflow_id):
    """Return an explicit color, or one derived from a workflow UUID."""
    color = str(color_override or "").strip().upper()
    if color:
        if not re.fullmatch(r"#[0-9A-F]{6}", color):
            raise ValueError(
                "Workflow color must be empty or use #RRGGBB format"
            )
        return color
    return _BLUEPRINT_COLOR_SCHEME[
        UUID(str(workflow_id)).int % len(_BLUEPRINT_COLOR_SCHEME)
    ]


_DEPRECATED_NAMES = {
    "QUALITATIVE_COLOR_SCHEME": _BLUEPRINT_COLOR_SCHEME,
    "resolve_workflow_color": _resolve_workflow_color,
}


def __getattr__(name):
    """Serve the deprecated colour names, with a DeprecationWarning."""
    if name in _DEPRECATED_NAMES:
        warnings.warn(
            f"biomero.constants.{name} is deprecated: the workflow color is "
            f"chosen by SLURM_Run_Workflow.py in biomero-scripts. It will be "
            f"removed after the scripts release that no longer uses it.",
            DeprecationWarning, stacklevel=2)
        return _DEPRECATED_NAMES[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
