import json
from io import BytesIO
from zipfile import ZipFile

import deploy_observability as observation
import server_ops as so


def test_history_merges_bluegreen_runs_and_late_recovery(tmp_path):
    def write_run(run_id, finished_at, *, result='success', trigger='blue-green'):
        run = tmp_path / 'deploy/MAIN/logs/runs' / run_id
        run.mkdir(parents=True)
        summary = {'environment': 'MAIN', 'runId': run_id, 'toSha': 'abcdef01',
                   'result': result, 'trigger': trigger, 'startedAt': '2026-12-09T09:00:00Z',
                   'finishedAt': finished_at}
        (run / 'run-summary.json').write_text(json.dumps(summary), encoding='utf-8-sig')
        return run

    old_event = {'environment': 'MAIN', 'type': 'deploy_success', 'runId': 'legacy',
                 'at': '2026-12-01T09:00:00Z'}
    write_run('published', '2026-12-09T06:10:00-03:00')
    known = {'environment': 'MAIN', 'type': 'deploy_success', 'runId': 'known',
             'at': '2026-12-09T09:07:00Z'}
    write_run('known', known['at'])
    write_run('build-only', '2026-12-09T09:20:00Z', trigger='blue-green-build')
    write_run('failed', '2026-12-09T09:05:00Z', result='failed')
    recovered = write_run('recovered', '2026-12-09T09:06:00Z', result='failed')
    (recovered / 'steps.json').write_text(json.dumps([
        {'id': 'schema_migrations', 'status': 'success', 'message': 'complete',
         'finishedAt': '2026-12-09T09:08:00Z'},
    ]))

    events = so.merge_deploy_history(tmp_path, ['MAIN', 'HOM'], [old_event, known])

    assert [(event['runId'], event['type']) for event in events] == [
        ('published', 'deploy_success'), ('recovered', 'deploy_success'),
        ('known', 'deploy_success'), ('failed', 'deploy_failed'), ('legacy', 'deploy_success'),
    ]
    assert events[1]['finishedAt'] == '2026-12-09T09:08:00Z'
    assert events[1]['durationSeconds'] == 480


def journal(tmp_path, phase='observing', run_id='publish-1'):
    folder = tmp_path / 'deploy/MAIN/bluegreen'
    folder.mkdir(parents=True, exist_ok=True)
    state = {'phase': phase, 'runId': run_id, 'active': 'B', 'candidate': 'B',
             'slots': {'A': {'sha': 'aaaaaaa'}, 'B': {'sha': 'bbbbbbb'}}}
    (folder / 'state.json').write_text(json.dumps(state))
    events = [{'at': '2026-12-01T10:00:00+00:00', 'runId': run_id,
               'phase': 'starting', 'error': None},
              {'at': '2026-12-01T10:00:05+00:00', 'runId': run_id,
               'phase': phase, 'error': None}]
    (folder / 'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events) + '\n')
    return folder


def test_runtime_promotion_survives_idle_legacy_and_missing_run_folder(tmp_path):
    journal(tmp_path)
    state = so.load_deploy_state(tmp_path, 'MAIN')
    assert state['status'] == 'promoting'
    assert state['runId'] == 'publish-1'
    assert state['targetSha'] == 'bbbbbbb'
    result = so.load_run_logs(tmp_path, 'MAIN', 'publish-1')
    assert result['found']
    assert result['currentStep']['runtimePhase'] == 'observing'
    assert result['currentStep']['status'] == 'running'
    assert result['activeLogKey'] == 'bluegreen.log'
    assert len(result['logs']['bluegreen.log']['parsed']) == 2


def test_preparing_does_not_replace_new_target_with_old_active(tmp_path):
    folder = journal(tmp_path, 'preparing')
    state = observation.read_json(folder / 'state.json')
    state.update(active='A', candidate=None)
    (folder / 'state.json').write_text(json.dumps(state))
    actual = observation.overlay_state(tmp_path, 'MAIN', {'targetSha': 'ccccccc', 'status': 'idle'})
    assert actual['targetSha'] == 'ccccccc'


def test_historical_run_never_inherits_current_publication(tmp_path):
    journal(tmp_path)
    assert not so.load_run_logs(tmp_path, 'MAIN', 'other-run')['found']
    assert observation.publication_step(tmp_path, 'MAIN', 'other-run') is None


def test_journal_incremental_offsets_and_partial_write(tmp_path):
    folder = journal(tmp_path)
    first = so.load_run_log_chunk(tmp_path, 'MAIN', 'publish-1', 'bluegreen.log', limit=1)
    assert first['nextFileOffset'] == 1
    with (folder / 'events.jsonl').open('a') as f:
        f.write('{"unfinished":')
    second = so.load_run_log_chunk(tmp_path, 'MAIN', 'publish-1', 'bluegreen.log', file_offset=1)
    assert len(second['lines']) == 1
    assert so.load_run_log_chunk(tmp_path, 'MAIN', 'publish-1', 'bluegreen.log', file_offset=2)['lines'] == []


def test_native_preparation_output_and_bom_steps_remain_available(tmp_path):
    run = tmp_path / 'deploy/MAIN/logs/runs/build-1'
    run.mkdir(parents=True)
    (run / 'bluegreen-prepare.log').write_text('Collecting django\nBuilding frontend\n')
    (run / 'steps.json').write_text(json.dumps([{'id': 'build_frontend', 'status': 'running', 'label': 'Build frontend'}]), encoding='utf-8-sig')
    progress = so.load_deploy_progress(tmp_path, 'MAIN', 'build-1', pipeline_status='idle', use_cache=False)
    assert progress['activeLogKey'] == 'bluegreen-prepare.log'
    assert len(progress['logPreview']['parsed']) == 2
    assert progress['currentStep']['id'] == 'build_frontend'
    assert 'bluegreen-prepare.log' in so.load_run_logs(tmp_path, 'MAIN', 'build-1')['logs']


def test_publication_only_logs_can_be_copied_and_downloaded(tmp_path):
    journal(tmp_path)
    copied = so.load_run_logs_for_copy(tmp_path, 'MAIN', 'publish-1')
    assert copied['ok'] and 'bluegreen.log' in copied['text']
    with ZipFile(BytesIO(so.build_run_logs_zip(tmp_path, 'MAIN', 'publish-1'))) as z:
        assert 'Observando' in z.read('bluegreen.log').decode()


def test_completed_run_is_not_kept_busy(tmp_path):
    journal(tmp_path, 'idle')
    assert observation.overlay_state(tmp_path, 'MAIN', {'status': 'idle'}) == {'status': 'idle'}
    assert so.load_run_logs(tmp_path, 'MAIN', 'publish-1')['currentStep']['status'] == 'success'


def test_invalid_run_cannot_read_parent_directory(tmp_path):
    journal(tmp_path)
    assert not so.load_run_logs(tmp_path, 'MAIN', '../publish-1')['found']
    assert so.build_run_logs_zip(tmp_path, 'MAIN', '..') is None


def test_retiring_previous_slot_keeps_new_pipeline_run_and_logs(tmp_path):
    journal(tmp_path, 'draining', run_id='old-run')
    legacy = tmp_path / 'deploy/MAIN/deploy-state.json'
    legacy.write_text(json.dumps({'status': 'validating', 'runId': 'new-run', 'targetSha': 'ccccccc'}))
    run = tmp_path / 'deploy/MAIN/logs/runs/new-run'
    run.mkdir(parents=True)
    (run / 'bluegreen-prepare.log').write_text('Preparation complete\n')
    state = so.load_deploy_state(tmp_path, 'MAIN')
    assert state['runId'] == 'new-run' and state['targetSha'] == 'ccccccc'
    actual = so.load_run_logs(tmp_path, 'MAIN', 'new-run')
    assert actual['currentStep']['runtimePhase'] == 'draining'
    assert actual['activeLogKey'] == 'bluegreen-prepare.log'
    assert actual['logPreview']['lines'] == ['Preparation complete']
