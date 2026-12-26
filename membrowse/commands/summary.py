"""Summary subcommand — retrieve memory footprint summaries from MemBrowse API."""

import json
import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Dict, Any

import requests
from jinja2 import TemplateError as Jinja2TemplateError

from ..api.client import MemBrowseClient
from ..auth.strategy import AuthContext, AuthType
from ..utils.summary_formatter import build_summary_template_context, render_jinja2_template

logger = logging.getLogger(__name__)

DEFAULT_API_URL = 'https://api.membrowse.com'
DEFAULT_TEMPLATE = Path(__file__).parent.parent / 'utils' / 'templates' / 'default_comment.j2'

# Exit code when MemBrowse has no report for the commit (e.g. its build was
# skipped), so that callers can tell it from a failure.
EXIT_NO_REPORT = 2

# Exit code when the commit's reports are, or may be, still on their way: its
# uploads are queued behind the build they are based on. Unlike EXIT_NO_REPORT
# this says nothing about the commit's memory. 3 is `membrowse report`'s code
# for an exceeded limit.
EXIT_PENDING = 4

# How long to wait for pending reports, and how often to ask, in seconds
DEFAULT_PENDING_WAIT = 300
PENDING_POLL_INTERVAL = 30


class _NoSummary(Exception):
    """The API has no summary for the commit; exit_code says why."""

    def __init__(self, exit_code: int, message: str):
        super().__init__(message)
        self.exit_code = exit_code


def _not_found_message(error: requests.exceptions.HTTPError) -> str:
    """The API's message in a 404, in lower case; '' for any other error."""
    response = error.response
    if response is None or response.status_code != 404:
        return ''
    try:
        return str(response.json().get('error', '')).lower()
    except (ValueError, AttributeError):
        return ''


def add_summary_parser(subparsers) -> argparse.ArgumentParser:
    """Add 'summary' subcommand parser."""
    parser = subparsers.add_parser(
        'summary',
        help='Retrieve memory footprint summary for a commit',
        description=(
            'Retrieve and display a memory footprint summary from the MemBrowse API.\n\n'
            'Shows memory region changes, section changes, and layout\n'
            'for all targets associated with the specified commit.'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        'commit_sha',
        help='Git commit SHA to retrieve summary for',
    )
    parser.add_argument(
        '--api-key',
        required=True,
        help='MemBrowse API key for authentication',
    )
    parser.add_argument(
        '--api-url',
        default=DEFAULT_API_URL,
        help=f'MemBrowse API base URL (default: {DEFAULT_API_URL})',
    )

    parser.add_argument(
        '--wait',
        type=int,
        default=DEFAULT_PENDING_WAIT,
        metavar='SECONDS',
        help='How long to wait for reports that are queued behind the build they are '
             f'based on (default: {DEFAULT_PENDING_WAIT}; 0: do not wait). Exits with '
             f'{EXIT_PENDING} if they are still pending then',
    )

    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        '--json',
        action='store_true',
        help='Output raw JSON response from API',
    )
    output_group.add_argument(
        '--template',
        type=str,
        metavar='PATH',
        help='Path to custom Jinja2 template (default: built-in template)',
    )

    return parser


def _fetch_summary(
    commit_sha: str,
    api_key: str,
    api_url: str,
) -> Dict[str, Any]:
    """
    Fetch summary from MemBrowse API.

    Returns:
        Summary response dictionary

    Raises:
        RuntimeError: If API request fails or returns an error
    """
    auth_context = AuthContext(
        auth_type=AuthType.API_KEY,
        api_key=api_key,
    )
    client = MemBrowseClient(auth_context, api_url)
    response = client.get_summary(commit_sha)

    if not response.get('success'):
        error_msg = response.get('error', 'Unknown error')
        raise RuntimeError(f"API request failed: {error_msg}")

    return response


def _wait_for_summary(args) -> Dict[str, Any]:
    """
    Fetch the summary, waiting up to args.wait seconds for pending reports.

    Raises:
        _NoSummary: If the commit has no report, or none yet
        requests.exceptions.HTTPError: For any other API error
    """
    deadline = time.monotonic() + args.wait
    was_pending = False
    while True:
        try:
            return _fetch_summary(args.commit_sha, args.api_key, args.api_url)
        except requests.exceptions.HTTPError as e:
            message = _not_found_message(e)
            if message.startswith('no reports found'):
                if was_pending:
                    # Uploaded, so not a skipped build
                    raise _NoSummary(EXIT_PENDING, "MemBrowse gave up on the queued reports "
                                     f"for commit {args.commit_sha}") from e
                raise _NoSummary(EXIT_NO_REPORT, "MemBrowse has no report for commit "
                                 f"{args.commit_sha}") from e
            if message.startswith('resource not found'):
                # Older servers answer both cases with this
                raise _NoSummary(EXIT_PENDING, "MemBrowse has no report for commit "
                                 f"{args.commit_sha}, or its reports are still pending "
                                 "(this server does not say which)") from e
            if not message.startswith('reports for this commit are pending'):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _NoSummary(EXIT_PENDING, f"The reports for commit {args.commit_sha} are "
                                 "still pending: they wait for the report of the build they "
                                 "are based on") from e
            if not was_pending:
                logger.warning("The reports for commit %s are pending; waiting up to %d seconds",
                               args.commit_sha, args.wait)
                was_pending = True
            time.sleep(min(PENDING_POLL_INTERVAL, remaining))


def run_summary(args) -> int:
    """
    Run summary subcommand.

    Returns:
        Exit code: 0 for success, EXIT_NO_REPORT (2) when MemBrowse has no
        report for the commit, EXIT_PENDING (4) when its reports are or may
        be still pending, 1 for any other error
    """
    try:
        response = _wait_for_summary(args)

        if args.json:
            print(json.dumps(response, indent=2))
        else:
            context = build_summary_template_context(response)
            template_path = args.template or str(DEFAULT_TEMPLATE)
            output = render_jinja2_template(template_path, context)
            # The comment has characters that a Windows code page lacks
            if hasattr(sys.stdout, 'reconfigure'):
                sys.stdout.reconfigure(encoding='utf-8')
            print(output)

        return 0

    except (FileNotFoundError, Jinja2TemplateError) as e:
        logger.error("Template error: %s", e)
        return 1
    except RuntimeError as e:
        logger.error("%s", e)
        return 1
    except _NoSummary as e:
        logger.warning("%s", e)
        return e.exit_code
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Summary command failed: %s", e)
        return 1
