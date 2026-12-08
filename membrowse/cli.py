#!/usr/bin/env python3
"""
Main CLI entry point for MemBrowse.

Provides a unified command-line interface with subcommands for memory analysis.
"""

import sys
import logging
import argparse

from .commands.report import add_report_parser, run_report
from .commands.onboard import add_onboard_parser, run_onboard
from .commands.summary import add_summary_parser, run_summary
from .commands.compare import add_compare_parser, run_compare
from .commands.metrics import add_metrics_parser, run_metrics

LOG_LEVELS = {
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "DEBUG": logging.DEBUG,
}

def create_parser() -> argparse.ArgumentParser:
    """
    Create the main argument parser with subcommands.

    Returns:
        Configured ArgumentParser
    """
    parser = argparse.ArgumentParser(
        prog='membrowse',
        description='Memory footprint analysis tool',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
subcommands:
  report    Generate memory footprint report (local or upload mode)
  compare   Compare two reports saved as JSON
  onboard   Analyze and upload memory footprints across historical commits
  summary   Retrieve memory footprint summary for a commit
  metrics   Attach benchmark metrics to a commit

examples:
  # Local mode - human-readable output (default)
  membrowse report firmware.elf "linker.ld"

  # Local mode - JSON output
  membrowse report firmware.elf "linker.ld" --json

  # Compare the build with a report saved earlier with --json-file
  membrowse report firmware.elf "linker.ld" --compare before.json

  # Upload mode - upload report to MemBrowse platform
  membrowse report firmware.elf "linker.ld" --upload \\
      --target-name esp32 --api-key "$API_KEY"

  # GitHub mode - auto-detect Git metadata from GitHub environment
  membrowse report firmware.elf "linker.ld" --upload --github \\
      --target-name stm32f4 --api-key "$API_KEY"

  # Onboard - analyze and upload last 50 commits
  membrowse onboard 50 "make build" build/firmware.elf \\
      esp32 "$API_KEY" https://api.membrowse.com --ld-scripts "linker.ld"

  # Summary - get memory footprint summary for a commit
  membrowse summary abc123 --api-key "$API_KEY"

  # Metrics - attach benchmark results to the current commit
  membrowse metrics -m "Boot time" "$BOOT_MS" ms -m CoreMark "$SCORE" \\
      --target-name stm32f4 --api-key "$API_KEY"

For more help on a subcommand:
  membrowse report --help
  membrowse compare --help
  membrowse onboard --help
  membrowse summary --help
  membrowse metrics --help
        """
    )

    # Global verbose option (applies to all subcommands)
    parser.add_argument(
        '-v', '--verbose',
        choices=LOG_LEVELS.keys(),
        default=list(LOG_LEVELS.keys())[0],
        help=f'Set logging verbosity level (default: {list(LOG_LEVELS.keys())[0]})'
    )

    # Create subparsers
    subparsers = parser.add_subparsers(
        title='subcommands',
        description='Available commands',
        dest='subcommand',
        required=True
    )

    # Add subcommand parsers
    add_report_parser(subparsers)
    add_compare_parser(subparsers)
    add_onboard_parser(subparsers)
    add_summary_parser(subparsers)
    add_metrics_parser(subparsers)

    return parser


def main() -> int:
    """
    Main entry point for the CLI.

    Returns:
        Exit code (0 for success, non-zero for error)
    """
    parser = create_parser()
    args = parser.parse_args()

    logging.basicConfig(
        level=LOG_LEVELS[args.verbose],
        format='%(levelname)s: %(message)s',
        stream=sys.stderr
    )

    # Route to appropriate subcommand
    if args.subcommand == 'report':
        return run_report(args)
    if args.subcommand == 'compare':
        return run_compare(args)
    if args.subcommand == 'onboard':
        return run_onboard(args)
    if args.subcommand == 'summary':
        return run_summary(args)
    if args.subcommand == 'metrics':
        return run_metrics(args)
    parser.print_help()
    return 1


if __name__ == '__main__':
    sys.exit(main())
