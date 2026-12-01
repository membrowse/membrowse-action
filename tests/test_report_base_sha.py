#!/usr/bin/env python3
"""--base-sha overrides the base detected from the GitHub event (the action's base_sha input)."""

import argparse
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from membrowse.commands.report import add_report_parser, run_report

REPORT = {'memory_regions': {}, 'symbols': []}
HEAD = 'a' * 40
EVENT_BASE = 'b' * 40
MERGE_PARENT = 'c' * 40


class TestReportBaseSha(unittest.TestCase):
    """The comparison base sent with a --github upload."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.elf = os.path.join(self.tmp, 'fw.elf')
        Path(self.elf).touch()

    def _commit_info(self, *argv):
        parser = argparse.ArgumentParser()
        add_report_parser(parser.add_subparsers())
        args = parser.parse_args([
            'report', self.elf, '--upload', '--github',
            '--api-key', 'k', '--target-name', 't', *argv])
        detected = {'commit_hash': HEAD, 'base_commit_hash': EVENT_BASE,
                    'pr_number': '7'}
        with patch('membrowse.commands.report.generate_report',
                   return_value=REPORT), \
                patch('membrowse.commands.report.detect_github_metadata',
                      return_value=detected), \
                patch('membrowse.commands.report._handle_upload_and_alerts',
                      return_value=0) as upload:
            self.assertEqual(run_report(args), 0)
        return upload.call_args.args[2]

    def test_event_base_by_default(self):
        """Without --base-sha the event's base stands."""
        info = self._commit_info()
        self.assertEqual(info['base_commit_hash'], EVENT_BASE)

    def test_base_sha_overrides_event_base(self):
        """--base-sha replaces the event's base; the rest of the detection stays."""
        info = self._commit_info('--base-sha', MERGE_PARENT)
        self.assertEqual(info['base_commit_hash'], MERGE_PARENT)
        self.assertEqual(info['commit_hash'], HEAD)
        self.assertEqual(info['pr_number'], '7')


if __name__ == '__main__':
    unittest.main()
