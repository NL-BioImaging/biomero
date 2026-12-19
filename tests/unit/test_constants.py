import pytest

from biomero import constants


def test_shallow_zarr_feature_flag_is_forwardable_to_omero_scripts():
    assert (
        constants.slurm_env.BIOMERO_SHALLOW_ZARR
        == "BIOMERO_SHALLOW_ZARR"
    )


def test_detached_worker_environment_names_are_stable():
    assert (
        constants.slurm_env.BIOMERO_DETACHED_WORKFLOWS
        == "BIOMERO_DETACHED_WORKFLOWS"
    )
    assert (
        constants.slurm_env.BIOMERO_MAX_ACTIVE_WORKFLOWS
        == "BIOMERO_MAX_ACTIVE_WORKFLOWS"
    )
    assert (
        constants.slurm_env.BIOMERO_SUPERVISOR_POLL_SECONDS
        == "BIOMERO_SUPERVISOR_POLL_SECONDS"
    )
    assert (
        constants.slurm_env.BIOMERO_SUPERVISOR_STARTUP_GRACE_SECONDS
        == "BIOMERO_SUPERVISOR_STARTUP_GRACE_SECONDS"
    )


def test_processed_data_folder_environment_name_is_stable():
    assert constants.slurm_env.PROCESSED_DATA_FOLDER == "PROCESSED_DATA_FOLDER"


def test_shallow_reconstruction_transfer_input_is_stable():
    assert (
        constants.transfer.RECONSTRUCT_SHALLOW_ZARR
        == "Reconstruct_Shallow_Zarr"
    )


def test_plate_label_preview_result_inputs_are_stable():
    assert (
        constants.results.IMPORT_PLATE_LABEL_PREVIEW
        == "Import_Plate_Label_Preview"
    )
    assert (
        constants.results.PLATE_LABEL_PREVIEW_NAME
        == "Plate_Label_Preview_Name"
    )


def test_file_output_target_contract_is_shared_by_workflow_and_results_scripts():
    assert (
        constants.workflow.OUTPUT_ATTACH_FILE_OUTPUTS_TARGET
        == "5a) File annotation destination"
    )
    assert (
        constants.results.OUTPUT_ATTACH_FILE_OUTPUTS_TARGET
        == "File output destination"
    )
    assert constants.file_output_targets.LEGACY == "legacy_input_container"
    assert constants.file_output_targets.AUTO == "auto"
    assert constants.file_output_targets.RESULT_DESTINATION == "result_destination"
    assert constants.file_output_targets.INPUT_CONTAINER == "input_container"
    assert constants.file_output_targets.INPUT_PARENT == "input_parent"
    assert constants.file_output_targets.USER_VALUES == (
        "auto",
        "result_destination",
        "input_container",
        "input_parent",
    )


# The colour helpers shipped in stable 2.8.x and are called by stable scripts;
# they stay available, deprecated, until the scripts release that drops them.

def test_deprecated_workflow_color_helper_still_works_and_warns():
    first = "00000000-0000-0000-0000-000000000000"
    second = "00000000-0000-0000-0000-000000000001"

    with pytest.warns(DeprecationWarning, match="resolve_workflow_color"):
        resolve = constants.resolve_workflow_color
    assert resolve("", first) == "#147EB3"
    assert resolve(None, first) == "#147EB3"
    assert resolve("", second) == "#29A634"
    assert resolve("#d33d17", first) == "#D33D17"
    with pytest.raises(ValueError, match="#RRGGBB"):
        resolve("red", first)


def test_deprecated_color_scheme_still_matches_blueprint_and_warns():
    with pytest.warns(DeprecationWarning, match="QUALITATIVE_COLOR_SCHEME"):
        scheme = constants.QUALITATIVE_COLOR_SCHEME
    assert scheme == (
        "#147EB3", "#29A634", "#D1980B", "#D33D17", "#9D3F9D",
        "#00A396", "#DB2C6F", "#8EB125", "#946638", "#7961DB")


def test_deprecated_names_can_be_imported_from_the_module():
    with pytest.warns(DeprecationWarning):
        from biomero.constants import resolve_workflow_color  # noqa: F401


def test_unknown_constant_is_an_attribute_error():
    with pytest.raises(AttributeError):
        constants.NO_SUCH_CONSTANT


def test_script_output_names_are_a_contract_between_scripts():
    """Producer and reader scripts must agree on these strings."""
    assert constants.results.MESSAGE_OUTPUT == "Message"
    assert constants.results.URL_OUTPUT == "URL"
    assert constants.results.FILE_ANNOTATION_OUTPUT == "File_Annotation"
    assert constants.results.RESULTS_PATH_OUTPUT == "Results_Path"
    assert constants.results.CANONICAL_INPUTS_OUTPUT == "Canonical_Inputs"
    assert constants.results.WORKFLOW_UUID_OUTPUT == "Workflow_UUID"


def test_launcher_param_names_are_a_persisted_contract():
    """Launcher task params are stored in the event store: values must not change."""
    assert constants.launcher_params.WORKFLOWS == "workflows"
    assert constants.launcher_params.SELECTED_OUTPUT == "selected_output"
    assert constants.launcher_params.GROUP == "group"
    assert constants.launcher_params.BATCHES == "batches"
    assert constants.launcher_params.BASE_INPUTS == "base_inputs"
    assert constants.launcher_params.EFFECTIVE_TYPE == "effective_type"
    assert constants.launcher_params.OUTPUT_SETTINGS == "output_settings"


def test_script_names_that_components_launch_are_stable():
    assert constants.IMPORT_RESULTS_SCRIPT == "SLURM_Import_Results.py"
    assert constants.CANCEL_WORKFLOW_SCRIPT == "SLURM_Cancel_Workflow.py"


def test_queue_load_keys_are_a_stored_contract():
    """OMERO.biomero reads the stored queue load by these keys."""
    assert constants.queue_load.CPU == "cpu"
    assert constants.queue_load.GPU == "gpu"
    assert constants.queue_load.GRES == "gres"


def test_cluster_status_setting_names_are_a_contract():
    """Deployments set the cluster status settings by these names."""
    assert (constants.slurm_env.BIOMERO_CLUSTER_STATUS_INTERVAL
            == "BIOMERO_CLUSTER_STATUS_INTERVAL")
    assert (constants.slurm_env.BIOMERO_CLUSTER_STATUS_RETENTION_DAYS
            == "BIOMERO_CLUSTER_STATUS_RETENTION_DAYS")


def test_file_transfer_output_and_cancel_params_are_a_contract():
    assert constants.file_transfer.SLURM_PATH_OUTPUT == "Slurm_Path"
    assert constants.cancel_workflow.WORKFLOW_ID == "Workflow_ID"
    assert constants.cancel_workflow.REASON == "Reason"


def test_cancel_outcomes_and_reason_limit_are_a_contract():
    """Callers map the outcomes to their answers and check the limit."""
    assert (constants.cancel_outcome.REQUESTED,
            constants.cancel_outcome.ALREADY_REQUESTED,
            constants.cancel_outcome.FINISHED,
            constants.cancel_outcome.NOT_ALLOWED,
            constants.cancel_outcome.NOT_FOUND) == (
        "requested", "already_requested", "finished", "not_allowed",
        "not_found")
    assert constants.CANCEL_REASON_MAX_LENGTH == 200


def test_names_already_shared_stay_pinned():
    """Used by several scripts; scripts take them from here, not literals."""
    assert constants.results.TASK_ID == "Task_ID"
    assert constants.results.OUTPUT_SLURM_JOB_ID == "SLURM Job Id"
    assert constants.results.OUTPUT_COMPLETED_JOB == "Completed Job"


def test_metadata_annotation_keys_are_stored_in_omero():
    """Map annotation keys written by core and scripts, read by OMERO.biomero."""
    assert constants.metadata_keys.WORKFLOW_ID == "Workflow_ID"
    assert constants.metadata_keys.JOB_ID == "Job_ID"
    assert constants.metadata_keys.TASK_ID == "Task_ID"
    assert constants.metadata_keys.BATCH_SUPERVISOR_WORKFLOW_ID == (
        "Batch_Supervisor_Workflow_ID")
