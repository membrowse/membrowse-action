"""
MemBrowse API Client

Provides MemBrowseClient class for interacting with the MemBrowse API:
uploading memory analysis reports, retrieving summaries, and attaching
benchmark metrics to commits.
"""

import copy
import json
import logging
import os
import random
import time
from typing import Dict, Any

import requests

from ..auth.strategy import AuthContext
from ..utils.version import package_version

logger = logging.getLogger(__name__)

PACKAGE_VERSION = package_version()


def _detect_ci_platform() -> str:
    """Detect the CI platform from environment variables."""
    if os.environ.get('GITLAB_CI'):
        return 'GitLab-CI'
    if os.environ.get('GITHUB_ACTIONS'):
        return 'GitHub-Actions'
    return 'CLI'


def _error_detail(response: Any) -> str:
    """The API's own error message, with a hint where it is not enough."""
    try:
        error = response.json().get('error')
    except (ValueError, AttributeError):
        return ""
    if not error:
        return ""
    detail = f"\nError: {error}"
    # The API does not say that a key is unknown, only that it has no project
    if response.status_code == 404 and error == 'Project not found':
        detail += " (no project matches this API key; check that the key is correct)"
    return detail


def _metrics_metadata(target_name: str, commit_sha: str) -> Dict[str, Any]:
    """The metadata block the /metrics endpoints identify a commit by."""
    return {'target_name': target_name, 'git': {'commit_hash': commit_sha}}


class MemBrowseClient:
    """Handles API requests to MemBrowse (reports, summaries, metrics)."""

    def __init__(self, auth_context: AuthContext, api_base_url: str):
        """
        Initialize client with authentication context.

        Args:
            auth_context: Authentication context with strategy and credentials
            api_base_url: API base URL (e.g., 'https://api.membrowse.com')
        """
        self.auth_context = auth_context
        self.api_base_url = api_base_url.rstrip('/')
        self.session = requests.Session()

        # Build headers based on auth strategy
        headers = auth_context.build_headers()
        ci_platform = _detect_ci_platform()
        headers['User-Agent'] = f'MemBrowse-Client/{PACKAGE_VERSION} ({ci_platform})'
        self.session.headers.update(headers)

    def upload_report(self, report_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Upload report to MemBrowse API.

        Args:
            report_data: The memory report data to upload

        Returns:
            Dict containing the parsed API response

        Raises:
            requests.exceptions.Timeout: If the request times out after all retries
            requests.exceptions.ConnectionError: If connection fails
            requests.exceptions.RequestException: For other request errors
            json.JSONDecodeError: If response cannot be parsed as JSON
        """
        # Create a copy to avoid mutating the input
        report_to_send = copy.deepcopy(report_data)

        # Add auth-specific metadata (e.g., github_context for tokenless uploads)
        metadata_additions = self.auth_context.get_metadata_additions()
        if metadata_additions:
            if 'metadata' not in report_to_send:
                report_to_send['metadata'] = {}
            report_to_send['metadata'].update(metadata_additions)

        url = f"{self.api_base_url}/upload"
        commit_hash = report_to_send.get('metadata', {}).get('git', {}).get('commit_hash', '')

        json_bytes = json.dumps(report_to_send).encode('utf-8')
        logger.debug("Uploading payload: %d bytes", len(json_bytes))
        return self._request_with_retry(
            'POST', url, log_context=commit_hash,
            data=json_bytes,
            headers={
                'Content-Type': 'application/json',
            },
        )

    def get_summary(self, commit_sha: str) -> Dict[str, Any]:
        """
        Get memory footprint summary for a commit from MemBrowse API.

        Args:
            commit_sha: Git commit SHA to retrieve summary for

        Returns:
            Dict containing the parsed API response

        Raises:
            requests.exceptions.Timeout: If the request times out after all retries
            requests.exceptions.ConnectionError: If connection fails
            requests.exceptions.RequestException: For other request errors
        """
        url = f"{self.api_base_url}/summary"
        # files=true has the platform aggregate changes.files for reports
        # stored before per-file deltas were recorded; reports that carry
        # them are returned as stored.
        return self._request_with_retry(
            'GET', url, params={'commit': commit_sha, 'files': 'true'})

    def upload_metrics(self, target_name: str, commit_sha: str,
                       metrics: Dict[str, Any]) -> Dict[str, Any]:
        """
        Attach benchmark metrics to a commit of an existing target.

        Args:
            target_name: Target the metrics belong to (it must already have
                a memory report uploaded)
            commit_sha: Full commit SHA the metrics were measured at
            metrics: {name: number} or {name: {"value": number, "unit": str}}

        Returns:
            Dict containing the parsed API response

        Raises:
            requests.exceptions.RequestException: If the request fails
        """
        metadata = _metrics_metadata(target_name, commit_sha)
        # github_context for a tokenless upload from a pull request
        metadata.update(self.auth_context.get_metadata_additions())
        return self._request_with_retry(
            'POST', f"{self.api_base_url}/metrics", log_context=commit_sha,
            json={'metadata': metadata, 'metrics': metrics})

    def _request_with_retry(
        self,
        method: str,
        url: str,
        log_context: str = "",
        **kwargs
    ) -> Dict[str, Any]:
        """
        Make HTTP request with retry logic.

        Args:
            method: HTTP method ('GET' or 'POST')
            url: Request URL
            log_context: Optional context string for log messages (e.g. commit hash)
            **kwargs: Additional arguments passed to requests

        Returns:
            Parsed JSON response
        """
        max_attempts = 5
        retry_delays = [10, 30, 60, 120]  # seconds between attempts

        prefix = f"({log_context}) " if log_context else ""

        prefix = f"({log_context}) " if log_context else ""

        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(
                    "%s%s %s (attempt %d of %d)...",
                    prefix, method, url, attempt, max_attempts
                )
                response = self.session.request(
                    method, url, timeout=120, **kwargs
                )
                response.raise_for_status()

                # Parse and return JSON response
                try:
                    return response.json()
                except ValueError as e:
                    raise ValueError(
                        f"Failed to parse JSON response from {url}: {e}"
                    ) from e

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt < max_attempts:
                    delay = retry_delays[attempt - 1] * random.uniform(1, 1.5)
                    logger.warning(
                        "%sRequest failed: %s. Retrying in %.1f seconds...",
                        prefix, str(e), delay
                    )
                    time.sleep(delay)
                    continue
                logger.error(
                    "%sRequest failed after %d attempts: %s", prefix, max_attempts, str(e)
                )
                raise type(e)(
                    f"Request to {url} failed after {max_attempts} "
                    f"attempts: {e}"
                ) from e
            except requests.exceptions.HTTPError as e:
                status_code = e.response.status_code if e.response is not None else None
                # Retry on 429 Too Many Requests, 503 Service Unavailable,
                # and gateway errors (502, 504)
                if status_code in (429, 502, 503, 504) and attempt < max_attempts:
                    delay = retry_delays[attempt - 1] * random.uniform(1, 1.5)
                    logger.warning(
                        "%sRequest failed with HTTP %d: %s. Retrying in %.1f seconds...",
                        prefix, status_code, str(e), delay
                    )
                    time.sleep(delay)
                    continue
                raise requests.exceptions.HTTPError(
                    f"HTTP error from {url}: {e}{_error_detail(e.response)}",
                    response=e.response
                ) from e
            except requests.exceptions.RequestException as e:
                raise requests.exceptions.RequestException(
                    f"Request to {url} failed: {e}"
                ) from e

        # This should never be reached, but added for safety
        raise requests.exceptions.RequestException(
            "Unexpected error: reached end of retry loop without success or exception"
        )


# Backward compatibility alias
MemBrowseUploader = MemBrowseClient
