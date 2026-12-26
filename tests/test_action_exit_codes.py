"""Exit codes of `membrowse report` and how the report and metrics actions
treat them: budget and limit alerts fail the job, errors only warn unless
fail_on_error is set."""

import argparse
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest import mock

import pytest

from membrowse.commands import report
from membrowse.commands.report import EXIT_ALERTS
from membrowse.commands.summary import EXIT_PENDING

ROOT = Path(__file__).resolve().parent.parent

ALERT_RESPONSE = {'success': True, 'data': {'alerts': {'budgets': [{
    'budget_name': 'Absolute limit', 'exceeded_regions': ['FLASH'],
    'current_usage': {'FLASH': 2048}, 'limits': {'FLASH': 1024},
    'exceeded_by': {'FLASH': 1024}}]}}}


def _upload(raw, dont_fail=False, response=None, error=None):
    args = argparse.Namespace(target_name='t', api_key='k', api_url='https://x',
                              identical=False, github=False,
                              dont_fail_on_alerts=dont_fail, output_raw_response=raw)
    side_effect = error or (lambda **_: (response or {'success': True, 'data': {}}, ''))
    with mock.patch.object(report, 'upload_report', side_effect=side_effect):
        return report._handle_upload_and_alerts(  # pylint: disable=protected-access
            {}, args, {'commit_hash': 'a' * 40})


@pytest.mark.parametrize('raw', [True, False])
def test_report_exit_codes(raw):
    """Alerts exit EXIT_ALERTS, an upload error 1, with or without the raw response."""
    assert _upload(raw) == 0
    assert _upload(raw, response=ALERT_RESPONSE) == EXIT_ALERTS
    assert _upload(raw, dont_fail=True, response=ALERT_RESPONSE) == 0
    assert _upload(raw, error=RuntimeError('400 Bad Request')) == 1


def test_raw_response_is_written_on_alerts(capsys):
    """The action reads the raw response even when alerts fail the step."""
    _upload(True, response=ALERT_RESPONSE)
    assert '"api_response"' in capsys.readouterr().out


def _step_script(action, marker):
    """The `run: |` script of the step whose header contains ``marker``
    (e.g. ``id: analysis``), read as text: PyYAML is not a dependency."""
    lines = (ROOT / action).read_text(encoding='utf-8').splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == marker)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == 'run: |')
    indent = len(lines[run]) - len(lines[run].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent('\n'.join(body)) + '\n'


shell_only = pytest.mark.skipif(sys.platform == 'win32',
                                reason='the action steps are bash scripts')


def _run_step(tmp_path, script, cli_exit, env):
    """Run an action step with `python -m membrowse` replaced by a stub that
    logs its arguments to ``calls``, prints {} and exits with cli_exit."""
    stub = tmp_path / 'python'
    stub.write_text(f'#!/bin/bash\necho "$*" >> {tmp_path}/calls\necho {{}}\nexit {cli_exit}\n',
                    encoding='utf-8')
    stub.chmod(0o755)
    script = script.replace('${{ steps.detect-python.outputs.python }}', str(stub))
    output = tmp_path / 'output'
    full_env = {**os.environ, 'RUNNER_TEMP': str(tmp_path), 'GITHUB_OUTPUT': str(output),
                **env}
    result = subprocess.run(['bash', '-e', '-c', script], env=full_env, cwd=tmp_path,
                            capture_output=True, text=True, check=False)
    return result.returncode, result.stdout + result.stderr


REPORT_ENV = {'INPUT_ELF': 'fw.elf', 'INPUT_TARGET_NAME': 'stm32', 'INPUT_API_KEY': 'k',
              'INPUT_VERBOSE': 'WARNING'}


@pytest.mark.parametrize('cli_exit, fail_on_error, job_exit, warns', [
    (0, 'false', 0, False),
    (EXIT_ALERTS, 'false', EXIT_ALERTS, False),   # alerts fail the job
    (EXIT_ALERTS, 'true', EXIT_ALERTS, False),
    (1, 'false', 0, True),                        # an error only warns ...
    (1, 'true', 1, False),                        # ... unless fail_on_error
    (2, 'false', 0, True),
])
@shell_only
def test_report_action(tmp_path, cli_exit, fail_on_error, job_exit, warns):
    """The report action fails on alerts and, by default, only warns on errors."""
    code, out = _run_step(tmp_path, _step_script('action.yml', 'id: analysis'), cli_exit,
                          {**REPORT_ENV, 'INPUT_FAIL_ON_ERROR': fail_on_error})
    assert code == job_exit
    assert ('::warning title=MemBrowse::No memory report was uploaded for stm32' in out) == warns
    assert 'report_path=' in (tmp_path / 'output').read_text(encoding='utf-8')


@pytest.mark.parametrize('cli_exit, fail_on_error, job_exit, warns', [
    (0, 'false', 0, False),
    (1, 'false', 0, True),
    (1, 'true', 1, False),
])
@shell_only
def test_metrics_action(tmp_path, cli_exit, fail_on_error, job_exit, warns):
    """The metrics action only warns on errors unless fail_on_error is set."""
    code, out = _run_step(tmp_path, _step_script('metrics-action/action.yml',
                                                 '- name: Upload metrics'), cli_exit,
                          {'INPUT_TARGET_NAME': 'stm32', 'INPUT_API_KEY': 'k',
                           'INPUT_METRICS': 'cycles=1', 'INPUT_VERBOSE': 'WARNING',
                           'INPUT_FAIL_ON_ERROR': fail_on_error})
    assert code == job_exit
    assert ('::warning title=MemBrowse::Metrics were not uploaded for stm32' in out) == warns


@shell_only
def test_comment_action_leaves_the_pr_alone_while_reports_are_pending(tmp_path):
    """Pending reports pass the job with a warning; neither the comment nor an
    open change request is touched."""
    code, out = _run_step(tmp_path, _step_script('comment-action/action.yml',
                                                 '- name: Post combined PR comment'),
                          EXIT_PENDING, {'INPUT_API_KEY': 'k', 'INPUT_COMMIT': 'a' * 40,
                                         'INPUT_REQUEST_CHANGES': 'true'})
    assert code == 0
    assert '::warning title=MemBrowse::No PR comment' in out
    assert 'github_comment' not in (tmp_path / 'calls').read_text(encoding='utf-8')
