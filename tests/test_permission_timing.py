import json
import sys
from types import SimpleNamespace

import pytest

from ci import measure_permission_modes


def run_workers(tmp_path, monkeypatch, script):
    worker = tmp_path / 'worker.py'
    worker.write_text(script, encoding='utf-8')
    output = tmp_path / 'report.json'
    monkeypatch.setattr(measure_permission_modes, '__file__', str(worker))
    monkeypatch.setattr(measure_permission_modes, 'WORKER_TIMEOUT_SECONDS', 2, raising=False)
    monkeypatch.setattr(sys, 'argv', ['measure_permission_modes', '--samples', '3', '--repeat', '1', '--output', str(output)])
    return measure_permission_modes.main(), json.loads(output.read_bytes())


def test_worker_timeout_preserves_previous_samples(tmp_path, monkeypatch):
    status, report = run_workers(tmp_path, monkeypatch, """
import json, time
from pathlib import Path
report = Path(__file__).with_name('report.json')
if report.exists() and json.loads(report.read_bytes())['samples']:
    time.sleep(15)
operations = [{'success': True, 'latency_ms': 1.0} for _ in range(2)]
print(json.dumps({'success': True, 'operations': operations}))
""")
    assert status == 1
    first, second, third = report['samples']
    assert first['sample'] == 0 and first['success'] and len(first['operations']) == 2
    assert second['sample'] == 1 and second['status'] == 'timeout' and second['success'] is False
    assert second['failure_elapsed_ms'] > 0 and second['latency_ms'] is None
    assert third['sample'] == 2 and third['status'] == 'not_run' and third['success'] is None


@pytest.mark.parametrize('stdout, exit_code', [('{"success":true}', 1), ('[]', 0), ('{"success":true}', 0),
                                             ('{"success":false,"operations":[]}', 0)])
def test_worker_protocol_failures_are_retained(tmp_path, monkeypatch, stdout, exit_code):
    status, report = run_workers(tmp_path, monkeypatch, f"print({stdout!r})\nraise SystemExit({exit_code})")
    assert status == 1
    record = report['samples'][0]
    assert record['success'] is False and record['latency_ms'] is None
    assert record['exit_code'] == exit_code and stdout in record['stdout']
    assert [r['status'] for r in report['samples'][1:]] == ['not_run', 'not_run']


@pytest.mark.parametrize('denied', [True, False], ids=['denied-before-start', 'cleanup-unconfirmed'])
def test_only_prelaunch_denials_allow_remaining_measurements(tmp_path, monkeypatch, denied):
    def fail(*_args, **_kwargs):
        raise measure_permission_modes.MeasurementFailure('unable to complete operation', before_launch=denied)

    monkeypatch.setattr(measure_permission_modes, 'issue_operation', fail)

    def worker(command, expected_operations):
        args = SimpleNamespace(mode='no-limit', repeat=expected_operations - 1)
        return measure_permission_modes.read_worker_record(json.dumps(measure_permission_modes.sample(args)), expected_operations)

    monkeypatch.setattr(measure_permission_modes, 'run_worker', worker)
    status, report = run_workers(tmp_path, monkeypatch, '')
    assert status == 1
    first, *remaining = report['samples']
    assert first['operations'][0]['latency_ms'] is None
    if denied:
        assert report['status'] == 'finished'
        assert all(len(r['operations']) == 2 and r['success'] is False for r in report['samples'])
    else:
        assert report['status'] == 'stopped' and len(first['operations']) == 1
        assert first['cleanup'] == 'unknown'
        assert [r['status'] for r in remaining] == ['not_run', 'not_run']


def test_budget_mode_stops_sampling_when_worker_cleanup_is_unknown(tmp_path, monkeypatch):
    calls = []

    def worker(command, expected_operations):
        calls.append(command)
        return {'success': False, 'status': 'timeout', 'cleanup': 'unknown', 'operations': []}

    output = tmp_path / 'budget.json'
    monkeypatch.setattr(measure_permission_modes, 'run_worker', worker)
    monkeypatch.setattr(
        sys, 'argv',
        ['measure_permission_modes', '--mode', 'no-limit', '--samples', '2', '--repeat', '1',
         '--realistic-files', '10', '--check-budgets', '--output', str(output)],
    )
    assert measure_permission_modes.main() == 1
    assert len(calls) == 1
    report = json.loads(output.read_bytes())
    assert report['status'] == 'stopped'
    assert report['small_samples'][1]['status'] == 'not_run'
    assert all(sample['status'] == 'not_run' for sample in report['realistic_samples'])


def test_realistic_workspace_fixture_and_scale_budgets(tmp_path):
    created = measure_permission_modes.populate_realistic_workspace(tmp_path, 50)
    assert len(created) == 50
    assert all((tmp_path / rel).is_file() for rel in created)

    def sample(cold=400, read=8, first=None, repeat=None):
        record = {'success': True, 'cold_start_ms': cold, 'read_median_ms': read}
        if first is not None:
            record['first_command_ms'] = first
            record['operations'] = [{'phase': 'first', 'latency_ms': first},
                                    {'phase': 'repeat', 'latency_ms': repeat}]
        return [record]

    small = sample()
    small_ops = sample(first=1100, repeat=420)
    budget = measure_permission_modes.evaluate_scale_budgets
    verdict = budget(small, sample(450, 10))
    assert verdict['passed'] is True and not verdict['violations']
    verdict = budget(small_ops, sample(420, 9, 1250, 450))
    assert verdict['passed'] is True
    assert verdict['realistic_first_command_median_ms'] == 1250.0
    assert verdict['realistic_repeat_command_median_ms'] == 450.0

    for baseline, candidate, message in (
        (small, sample(6200, 10), 'cold_start_ms'),
        (small, sample(450, 95), 'scaled'),
        (small_ops, sample(420, 9, 6500, 450), 'first_command_ms'),
        (small_ops, sample(420, 9, 1250, 1800), 'Repeat command latency scaled'),
    ):
        verdict = budget(baseline, candidate)
        assert verdict['passed'] is False and any(message in v for v in verdict['violations']), verdict
