"""Tests for how `membrowse report --upload` reports API errors."""

import json
import logging
from unittest import mock

import pytest
import requests

from membrowse.cli import create_parser
from membrowse.commands.report import run_report


def _upload(caplog, status, body):
    """Upload against an API that always answers with this error.

    Returns (exit code, logged errors)."""
    response = requests.Response()
    response.status_code = status
    response.reason = 'Error'
    response.url = 'https://x/upload'
    response._content = json.dumps(body).encode()  # pylint: disable=protected-access
    args = create_parser().parse_args([
        'report', '--identical', '--upload', '--api-key', 'k', '--target-name', 't',
        '--no-git', '--commit-sha', 'a' * 40, '--api-url', 'https://x'])
    with mock.patch('requests.Session.request', return_value=response), \
            caplog.at_level(logging.ERROR):
        code = run_report(args)
    return code, '\n'.join(
        r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


@pytest.mark.parametrize('error, hint', [
    ('Project not found', True),
    ('Project not found or not open source', False),  # tokenless: there is no key
    ('Endpoint not found', False),
])
def test_unknown_api_key_is_named_once(caplog, error, hint):
    """An unknown key's 404 points at the key, and errors are logged once."""
    code, errors = _upload(caplog, 404, {'error': error})
    assert code == 1
    assert errors.count(error) == 1
    assert ('check that the key is correct' in errors) == hint
