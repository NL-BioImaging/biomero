import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4
import shlex

import pytest

from biomero.slurm_client import SlurmClient


def test_default_is_disabled_without_remote_calls():
    client = SlurmClient(config_only=True)
    client.run_commands = MagicMock()
    assert client.shallow_results_on_slurm(
        '/data', uuid4(), None, helper_image='registry/helper:0.1.0') is None
    client.run_commands.assert_not_called()
    assert client.get_shallower_job_params() == ['--cpus-per-task=1']


def test_shallower_is_cpu_only_and_quotes_paths():
    client = SlurmClient(config_only=True, remote_shallow_zarr=True,
                         remote_shallower_partition='cpu',
                         slurm_global_job_params=[' --gres=gpu:1', ' --gpus=1', ' --mem=4G'])
    from biomero.remote_shallower import build_helper_command
    command = build_helper_command(
        client, '/scratch/path with spaces', '/sif/helper.sif',
        '/state/input.json', str(uuid4()), image='registry/helper:0.1.0')
    assert '--gres' not in command
    assert '--gpus' not in command
    assert '--partition=cpu' in command
    assert '--mem=4G' in command
    assert '--containall' in command
    assert 'normalize-tree' in command


def test_image_spec_describes_the_image_the_caller_gives():
    from biomero.remote_shallower import image_spec
    client = SimpleNamespace(slurm_converters_path='/images')
    spec = image_spec(client, 'registry/helper:0.1.0-beta.11')
    assert spec['source'] == 'registry/helper'
    assert spec['version'] == '0.1.0-beta.11'
    assert spec['destination'].startswith('/images/shallower-')


@pytest.mark.parametrize('image', ['', None])
def test_image_spec_requires_an_image(image):
    from biomero.remote_shallower import image_spec
    client = SimpleNamespace(slurm_converters_path='/images')
    with pytest.raises(ValueError, match='No remote shallower helper image'):
        image_spec(client, image)


@pytest.mark.parametrize('key', ['remote_shallower_image',
                                 'remote_shallower_version'])
def test_helper_image_is_not_configurable(key):
    """The caller names the helper image; the INI and constructor do not."""
    assert not hasattr(SlurmClient(config_only=True), key)
    with pytest.raises(TypeError):
        SlurmClient(config_only=True, **{key: 'registry/helper:0.1.0'})


def test_setup_slurm_leaves_the_helper_image_to_the_caller(caplog):
    client = SlurmClient(config_only=True, remote_shallow_zarr=True)
    client.validate = MagicMock(return_value=True)
    client.setup_directories = MagicMock()
    client.setup_job_scripts = MagicMock()
    client.prepare_converters = MagicMock(return_value=[{'kind': 'converter'}])
    client.setup_container_images = MagicMock(return_value=42)
    client.check_remote_commands_available = MagicMock(return_value=[])
    with caplog.at_level('DEBUG'):
        assert client.setup_slurm() == 42
    client.setup_container_images.assert_called_once_with(
        extra_image_specs=[{'kind': 'converter'}])
    assert not [r for r in caplog.records if 'helper image' in r.getMessage()]


def _fake_capabilities(**attributes):
    capabilities = ModuleType('biomero_shallower.capabilities')
    for name, value in attributes.items():
        setattr(capabilities, name, value)
    return capabilities


def test_resolve_helper_image_returns_the_installed_shallowers_image():
    from biomero.remote_shallower import resolve_helper_image
    capabilities = _fake_capabilities(
        helper_image=Mock(return_value='registry/helper:1'))
    with patch.dict(sys.modules,
                    {'biomero_shallower.capabilities': capabilities}):
        assert resolve_helper_image() == 'registry/helper:1'


@pytest.mark.parametrize('capabilities', [
    _fake_capabilities(helper_image=Mock(side_effect=ValueError('dev'))),
    _fake_capabilities(helper_image=Mock(side_effect=RuntimeError('no repo'))),
    _fake_capabilities(),  # a shallower without helper_image()
    None,  # the package is not installed
], ids=['value-error', 'runtime-error', 'no-function', 'not-installed'])
def test_resolve_helper_image_warns_once_and_returns_none(caplog, capabilities):
    from biomero.remote_shallower import resolve_helper_image
    with patch.dict(sys.modules,
                    {'biomero_shallower.capabilities': capabilities}), \
            caplog.at_level('DEBUG'):
        assert resolve_helper_image() is None
    assert [r.levelname for r in caplog.records] == ['WARNING']
    assert 'remote shallowing is skipped' in caplog.records[0].getMessage()


def test_tool_version_is_read_from_installed_image_labels():
    import json
    from biomero.remote_shallower import installed_tool_version
    client = SimpleNamespace(run_commands=MagicMock(return_value=SimpleNamespace(
        ok=True, stdout=json.dumps({'data': {'attributes': {'labels': {
            'org.opencontainers.image.version': '9.2.1b3'}}}}))))
    assert installed_tool_version(client, '/images/helper image.sif') == '9.2.1b3'
    command = client.run_commands.call_args.args[0][0]
    assert 'inspect --json --labels' in command
    assert "'/images/helper image.sif'" in command


def test_runtime_capabilities_and_expected_version_are_enforced():
    import json
    from biomero.remote_shallower import validate_installed_tool
    labels = {
        'org.opencontainers.image.version': '0.1.0b4',
        'org.biomeroproject.shallower.capability-schema': '1',
        'org.biomeroproject.shallower.runtime-contracts': '1',
        'org.biomeroproject.shallower.manifest-schemas': '2',
        'org.biomeroproject.shallower.migrations': (
            'schema-1-to-2,schema-1-path-only-labels'),
    }
    client = SimpleNamespace(
        run_commands=MagicMock(return_value=SimpleNamespace(
            ok=True,
            stdout=json.dumps({'data': {'attributes': {'labels': labels}}}),
        )),
    )

    assert validate_installed_tool(
        client, '/images/helper.sif',
        expected_version='0.1.0-beta.4') == '0.1.0b4'


@pytest.mark.parametrize(
    'removed,changed,error',
    [
        ('org.biomeroproject.shallower.capability-schema', None,
         'capability metadata'),
        ('org.biomeroproject.shallower.runtime-contracts', None,
         'does not declare'),
        (None, ('org.biomeroproject.shallower.runtime-contracts', '2'),
         'runtime contract 1'),
        (None, ('org.biomeroproject.shallower.manifest-schemas', '1'),
         'manifest schema 2'),
    ],
)
def test_runtime_capabilities_fail_closed(removed, changed, error):
    import json
    from biomero.remote_shallower import validate_installed_tool
    labels = {
        'org.opencontainers.image.version': '0.1.0b4',
        'org.biomeroproject.shallower.capability-schema': '1',
        'org.biomeroproject.shallower.runtime-contracts': '1',
        'org.biomeroproject.shallower.manifest-schemas': '2',
        'org.biomeroproject.shallower.migrations': 'schema-1-to-2',
    }
    if removed:
        labels.pop(removed)
    if changed:
        labels[changed[0]] = changed[1]
    client = SimpleNamespace(
        run_commands=MagicMock(return_value=SimpleNamespace(
            ok=True,
            stdout=json.dumps({'data': {'attributes': {'labels': labels}}}),
        )),
    )

    with pytest.raises((ValueError, RuntimeError), match=error):
        validate_installed_tool(client, '/images/helper.sif')


def test_runtime_rejects_installed_version_mismatch():
    import json
    from biomero.remote_shallower import validate_installed_tool
    labels = {
        'org.opencontainers.image.version': '0.1.0b3',
        'org.biomeroproject.shallower.capability-schema': '1',
        'org.biomeroproject.shallower.runtime-contracts': '1',
        'org.biomeroproject.shallower.manifest-schemas': '2',
    }
    client = SimpleNamespace(
        run_commands=MagicMock(return_value=SimpleNamespace(
            ok=True,
            stdout=json.dumps({'data': {'attributes': {'labels': labels}}}),
        )),
    )

    with pytest.raises(RuntimeError, match='does not match expected'):
        validate_installed_tool(
            client, '/images/helper.sif', expected_version='0.1.0b4')


@pytest.mark.parametrize('output', ['{}', 'not json'])
def test_missing_tool_version_is_rejected(output):
    from biomero.remote_shallower import installed_tool_version
    client = SimpleNamespace(run_commands=MagicMock(return_value=SimpleNamespace(
        ok=True, stdout=output)))
    with pytest.raises(ValueError, match='OCI labels'):
        installed_tool_version(client, '/images/helper.sif')


def test_shallowing_and_recovery_have_distinct_job_names():
    from biomero.remote_shallower import build_helper_command
    client = SlurmClient(config_only=True)
    task_id = str(uuid4())
    names = []
    for recovery in (False, True):
        command = build_helper_command(
            client, '/out', '/helper.sif', '/manifest', task_id,
            image='helper:0.1.0', recovery=recovery)
        names.append(next(arg for arg in shlex.split(command)
                          if arg.startswith('--job-name=')))
    assert names[0] == '--job-name=biomero-shallower-' + task_id
    assert names[1] == '--job-name=biomero-recovery-' + task_id


def test_submission_uses_explicit_reconciliation_identity():
    from biomero.remote_shallower import _submit_helper_job
    client = SlurmClient(config_only=True, slurm_data_path='/data')
    client.run_commands = MagicMock(return_value=SimpleNamespace(
        ok=True, exited=0, stdout='Submitted batch job 123\n'))
    assert _submit_helper_job(client, 'sbatch --parsable worker.sh', '/state/recovery',
                        job_name='biomero-recovery-task') == 123
    script = shlex.split(client.run_commands.call_args.args[0][0])[-1]
    assert '--name=biomero-recovery-task' in script


@pytest.mark.parametrize('executable,expected', [('7z', "'-xr!*.biomero-lock'"),
                                               ('zip', "-x '*.biomero-lock'")])
@pytest.mark.parametrize('remote_shallow_zarr', [False, True])
def test_internal_locks_are_always_excluded(executable, expected,
                                            remote_shallow_zarr):
    """Lock files never ship in a results archive, whatever the feature flag."""
    client = SlurmClient(config_only=True, slurm_zip_cmd=executable,
                         remote_shallow_zarr=remote_shallow_zarr)
    assert expected in client.get_zip_command('/data', 'results')


def test_sbatch_wrap_command_applies_site_defaults():
    client = SlurmClient(config_only=True, slurm_default_partition='cpu',
                         slurm_global_job_params=['--account=lab'])
    command = shlex.split(client.build_sbatch_wrap_command(
        'echo "a b"', job_name='my job', output_path='/logs/%j.log'))
    assert command[:3] == ['sbatch', '--parsable', '--export=NONE']
    assert '--partition=cpu' in command
    assert '--account=lab' in command
    assert '--job-name=my job' in command
    assert '--output=/logs/%j.log' in command
    assert command[-1] == '--wrap=echo "a b"'


def test_sbatch_wrap_command_accepts_explicit_job_params():
    client = SlurmClient(config_only=True, slurm_default_partition='cpu')
    command = client.build_sbatch_wrap_command(
        'true', job_name='j', output_path='/o', job_params=['--time=1'])
    assert '--time=1' in command and '--partition' not in command


def test_workflow_tasks_are_read_once_and_filtered():
    client = SlurmClient(config_only=True)
    first = SimpleNamespace(task_name='a', input_data='/x')
    second = SimpleNamespace(task_name='b', input_data='/x')
    third = SimpleNamespace(task_name='b', input_data='/y')
    workflow = SimpleNamespace(tasks=[1, 2, 3])
    records = {'wf': workflow, 1: first, 2: second, 3: third}
    client.workflowTracker = MagicMock()
    client.workflowTracker.repository.get.side_effect = (
        lambda key: workflow if str(key) == str(workflow_id) else records[key])
    workflow_id = uuid4()
    assert client.get_workflow_tasks(workflow_id) == [first, second, third]
    assert client.get_workflow_tasks(workflow_id, task_name='b') == [second, third]
    assert client.get_workflow_tasks(
        workflow_id, task_name='b', input_data='/x') == [second]


HELPER_CLIENT_SETTINGS = dict(
    config_only=True, remote_shallow_zarr=True,
    remote_shallower_workers=2, remote_shallower_partition='cpu',
    slurm_default_partition='gpu', slurm_global_job_params=[' --account=lab'])
GOLDEN_HELPER_COMMAND = (
    'runtime=$(command -v apptainer || command -v singularity); '
    'test -n "$runtime"; exec "$runtime" exec --containall --cleanenv '
    '--env SLURM_JOB_ID="$SLURM_JOB_ID" '
    '--bind /scratch/out:/results:rw '
    '--bind /state/canonical.json:/canonical.json:ro /sif/helper.sif '
    'biomero-shallower normalize-tree --returned-zarr /results '
    '--canonical-inputs /canonical.json --contract-version 1 '
    '--failure-policy keep-full '
    '--report /results/.biomero-shallow-batch.json --identity-workers 2 '
    '--image registry/helper:0.1.0 --task-id tid')


@pytest.mark.parametrize('recovery,job_name,suffix', [
    (False, 'biomero-shallower-tid', ''),
    (True, 'biomero-recovery-tid', ' --recover-only')])
def test_helper_command_golden(recovery, job_name, suffix):
    from biomero.remote_shallower import build_helper_command
    client = SlurmClient(**HELPER_CLIENT_SETTINGS)
    command = build_helper_command(
        client, '/scratch/out', '/sif/helper.sif', '/state/canonical.json',
        'tid', recovery=recovery, image='registry/helper:0.1.0')
    assert shlex.split(command) == [
        'sbatch', '--parsable', '--export=NONE', '--cpus-per-task=2',
        '--partition=cpu', '--account=lab', f'--job-name={job_name}',
        '--output=/state/canonical.json.%j.log',
        '--wrap=' + GOLDEN_HELPER_COMMAND + suffix]


def test_helper_command_uses_the_requested_contract_version():
    from biomero.remote_shallower import build_helper_command
    client = SlurmClient(**HELPER_CLIENT_SETTINGS)
    command = build_helper_command(
        client, '/scratch/out', '/sif/helper.sif', '/state/canonical.json',
        'tid', image='registry/helper:0.1.0', contract_version=7)
    assert '--contract-version 7 ' in command
    assert '--contract-version 1 ' not in command


@pytest.mark.parametrize('polling_interval,expected', [(None, 15), (7, 7)])
def test_wait_passes_the_polling_interval_to_the_job(
        caplog, polling_interval, expected):
    from biomero import remote_shallower
    job = MagicMock()
    job.wait_for_completion.return_value = 'COMPLETED'
    job.completed.return_value = True
    arguments = {} if polling_interval is None else {
        'polling_interval': polling_interval}
    with patch.object(remote_shallower.SlurmJob, 'from_job_id',
                      return_value=job) as from_job_id, \
         caplog.at_level('INFO', logger='biomero.remote_shallower'):
        state = remote_shallower.wait_for_helper_job(
            MagicMock(), 55, **arguments)
    assert state == 'COMPLETED'
    from_job_id.assert_called_once_with(55, slurm_polling_interval=expected)
    messages = [record.getMessage() for record in caplog.records
                if record.levelname == 'INFO']
    assert 'Waiting for remote shallower Slurm job 55' in messages
    assert ('Remote shallower Slurm job 55 finished with state COMPLETED'
            in messages)


class RecordingClient:
    """Fake remote that records the commands of the manifest publication."""

    slurm_lock_cmd = SlurmClient._DEFAULT_SLURM_LOCK_CMD

    def __init__(self, manifest_json):
        self.manifest_json = manifest_json
        self.commands = []

    def run_commands(self, commands, **kwargs):
        self.commands.append(commands[0])
        stdout = '' if len(self.commands) == 1 else self.manifest_json
        return SimpleNamespace(ok=True, stdout=stdout)

    def put(self, stream, path):
        pass


@pytest.mark.parametrize('arguments,expected_wait', [
    ({}, 30), ({'lock_wait_seconds': 9}, 9)])
def test_manifest_publication_waits_for_the_lock(arguments, expected_wait):
    from biomero.remote_shallower import publish_or_verify_manifest
    client = RecordingClient('{"a": 1}')
    canonical = SimpleNamespace(to_dict=lambda: {'a': 1})
    publish_or_verify_manifest(client, '/state/canonical.json', canonical,
                               submitted=False, **arguments)
    publish_command = next(command for command in client.commands
                           if command.startswith('flock '))
    assert publish_command.startswith(
        f"flock -w {expected_wait} -E 200 /state/canonical.json.lock sh -c ")


def _fabric_result(exited):
    from invoke.runners import Result
    return Result(stdout='', stderr='', exited=exited, command='sbatch')


def test_workflow_and_task_reads_go_through_the_tracker():
    client = SlurmClient(config_only=True)
    client.workflowTracker = MagicMock()
    workflow_id = uuid4()
    assert client.get_workflow(str(workflow_id)) is (
        client.workflowTracker.repository.get.return_value)
    client.workflowTracker.repository.get.assert_called_with(workflow_id)
    task_id = uuid4()
    client.get_task(task_id)
    client.workflowTracker.repository.get.assert_called_with(task_id)


def test_a_rejected_helper_submission_returns_none_and_skips_the_digest():
    from biomero.constants import SUBMISSION_REJECTED_EXIT_CODE
    from biomero.remote_shallower import _submit_helper_job
    client = SlurmClient(config_only=True, slurm_data_path='/data')
    client.submit_job_once = MagicMock(return_value=SimpleNamespace(
        ok=False, exited=SUBMISSION_REJECTED_EXIT_CODE, stdout=''))
    assert _submit_helper_job(client, 'sbatch w.sh', '/state/x', job_name='n') is None
    options = client.submit_job_once.call_args.kwargs
    assert options['raise_on_rejection'] is False
    assert options['verify_command_unchanged'] is False


def test_the_manifest_lock_uses_the_configured_lock_command():
    from biomero.remote_shallower import publish_or_verify_manifest
    client = SlurmClient(config_only=True)
    client.slurm_lock_cmd = 'mylock {busy_exit_code} {lock_file}'
    client.put = MagicMock()
    absent = SimpleNamespace(ok=True, stdout='', exited=0)
    present = SimpleNamespace(ok=True, stdout='{"inputs": [1]}', exited=0)
    client.run_commands = MagicMock(side_effect=[absent, present, absent])
    publish_or_verify_manifest(client, '/state/canonical.json',
                      SimpleNamespace(to_dict=lambda: {'inputs': [1]}),
                      submitted=False)
    published = next(call.args[0][0] for call in client.run_commands.call_args_list
                     if 'sh -c' in call.args[0][0])
    assert published.startswith("mylock 200 /state/canonical.json.lock sh -c")


def test_an_unparsable_job_id_is_an_unresolved_submission():
    from biomero.remote_shallower import _submit_helper_job
    client = SlurmClient(config_only=True, slurm_data_path='/data')
    client.submit_job_once = MagicMock(return_value=SimpleNamespace(
        ok=True, exited=0, stdout='no job id here'))
    with pytest.raises(RuntimeError, match='unresolved'):
        _submit_helper_job(client, 'sbatch w.sh', '/state/x', 'n')


def test_global_flags_owned_by_the_helper_job_are_excluded():
    client = SlurmClient(
        config_only=True, remote_shallower_workers=2,
        slurm_global_job_params=[' --account=lab', ' --gres=gpu:1',
                                 ' --gpus-per-node=1', ' --job-name=global',
                                 ' --output=/global.log'])
    assert client.get_shallower_job_params() == [
        '--cpus-per-task=2', '--account=lab']
    command = shlex.split(client.build_sbatch_wrap_command(
        'true', job_name='mine', output_path='/mine.log'))
    assert '--account=lab' in command and '--gres=gpu:1' in command
    assert '--job-name=global' not in command
    assert '--output=/global.log' not in command
