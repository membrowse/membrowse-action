"""'west membrowse': run 'membrowse report' on a Zephyr build directory."""

import argparse
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

from west.commands import Verbosity, WestCommand

MEMBROWSE_ROOT = Path(__file__).resolve().parents[2]

DESCRIPTION = """\
Report the memory footprint of a Zephyr build: usage of each memory region
and the largest symbols. The ELF, linker script and map file are taken from
the build directory. With sysbuild, every image is reported.

Nothing is uploaded unless --upload is given."""

EPILOG = """\
Other options are passed on to 'membrowse report', for example:
  --all-symbols       show all symbols, not only the largest
  --json              print the report as JSON (one image only)
  --json-file PATH    also write the report as JSON (one image only)
  --compare PATH      show what changed since a report saved with
                      --json-file (one image only)
  --upload            upload to MemBrowse (needs an account and --api-key)
  --target-name NAME  target to upload to (default: the board target, e.g.
                      nrf52840dk_nrf52840)

With sysbuild, images other than the default one are uploaded to
<target name>-<domain>, e.g. nrf52840dk_nrf52840-mcuboot. Git metadata is
read from the repository that holds the application.

examples:
  west membrowse
  west membrowse -d build/my_app --domain mcuboot
  west membrowse --upload --api-key "$MEMBROWSE_API_KEY"
"""


def read_kconfig(path: Path) -> Dict[str, str]:
    """Read the symbols that are set in a Kconfig .config file."""
    config = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        name, sep, value = line.partition('=')
        if sep and name.startswith('CONFIG_'):
            config[name] = value.strip('"')
    return config


def default_target_name(config: Dict[str, str]) -> str:
    """Board target with '/' and '@' replaced, e.g. nrf52840dk_nrf52840."""
    board = config.get('CONFIG_BOARD_TARGET') or config['CONFIG_BOARD']
    return re.sub(r'[/@]', '_', board)


def application_source_dir(build_dir: Path) -> Optional[str]:
    """Application directory an image was built from, from its CMake cache."""
    cache = build_dir / 'CMakeCache.txt'
    if not cache.is_file():
        return None
    match = re.search(r'^APPLICATION_SOURCE_DIR:\w+=(.+)$',
                      cache.read_text(encoding='utf-8'), re.MULTILINE)
    return match.group(1) if match else None


def use_git_repository_of(source_dir: str) -> None:
    """Make git commands use the repository that holds source_dir.

    The workspace root, where west is usually run, is not a repository.
    A GIT_DIR set by the user is kept.
    """
    if 'GIT_DIR' in os.environ:
        return
    result = subprocess.run(
        ['git', '-C', source_dir, 'rev-parse',
         '--absolute-git-dir', '--show-toplevel'],
        capture_output=True, text=True, check=False)
    if result.returncode == 0:
        git_dir, work_tree = result.stdout.splitlines()
        os.environ['GIT_DIR'] = git_dir
        os.environ['GIT_WORK_TREE'] = work_tree


class MemBrowse(WestCommand):
    """The 'west membrowse' extension command."""

    def __init__(self):
        super().__init__(
            'membrowse',
            'report the memory footprint of a Zephyr build',
            DESCRIPTION,
            accepts_unknown_args=True)

    def do_add_parser(self, parser_adder):
        parser = parser_adder.add_parser(
            self.name, help=self.help, description=self.description,
            epilog=EPILOG, allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument(
            '-d', '--build-dir',
            help='build directory (default: found like "west flash" does)')
        parser.add_argument(
            '--domain', action='append', dest='domains', metavar='DOMAIN',
            help='sysbuild image to report; repeatable (default: all)')
        return parser

    def do_run(self, args, unknown):
        build_dir, domains = self._load_domains(args.build_dir)
        default = domains.get_default_domain()
        selected = domains.get_domains(args.domains)

        create_parser, run_report = self._import_membrowse()
        logging.basicConfig(
            level=logging.DEBUG if self.verbosity >= Verbosity.DBG else logging.INFO,
            format='%(levelname)s: %(message)s', stream=sys.stderr)

        runs = [(domain, self._report_args(create_parser(), domain, default, unknown))
                for domain in selected]

        options = runs[0][1]
        if len(runs) > 1 and (options.json or options.json_file or options.compare
                              or options.output_raw_response):
            names = ', '.join(domain.name for domain in selected)
            self.die(f'JSON output and --compare are for one image; pick one with --domain: {names}')

        if options.upload:
            source_dir = application_source_dir(Path(default.build_dir))
            use_git_repository_of(source_dir or str(build_dir))

        exit_codes = []
        for domain, report_args in runs:
            if len(runs) > 1:
                self.banner(f'{domain.name} ({report_args.target_name})')
                sys.stdout.flush()
            exit_codes.append(run_report(report_args))
        # An error (1) outranks a budget alert
        sys.exit(1 if 1 in exit_codes else max(exit_codes))

    def _load_domains(self, build_dir_arg):
        """Find the build directory and its images with Zephyr's own helpers."""
        zephyr_base = os.environ.get('ZEPHYR_BASE')
        if not zephyr_base:
            self.die('ZEPHYR_BASE is not set; run this in a Zephyr workspace')
        sys.path.append(str(Path(zephyr_base) / 'scripts' / 'west_commands'))
        # pylint: disable-next=import-error,import-outside-toplevel
        from build_helpers import find_build_dir, is_zephyr_build, load_domains

        build_dir = find_build_dir(build_dir_arg, guess=True)
        if not is_zephyr_build(build_dir):
            self.die(f'{build_dir} is not a Zephyr build directory; '
                     'run "west build" first or use --build-dir')
        return Path(build_dir), load_domains(build_dir)

    def _import_membrowse(self):
        """Import this checkout's membrowse package."""
        sys.path.insert(0, str(MEMBROWSE_ROOT))
        try:
            # pylint: disable-next=import-outside-toplevel
            from membrowse.cli import create_parser
            # pylint: disable-next=import-outside-toplevel
            from membrowse.commands.report import run_report
        except ImportError as e:
            self.die(f'{e}; install the dependencies with '
                     '"west packages -m membrowse pip --install"')
        return create_parser, run_report

    def _report_args(self, parser, domain, default, extra_args):
        """Parsed 'membrowse report' arguments for one sysbuild domain."""
        image_args, config = self._image_args(Path(domain.build_dir))
        report_args = parser.parse_args(['report', *image_args, *extra_args])
        target = report_args.target_name or default_target_name(config)
        if domain.name != default.name:
            target += f'-{domain.name}'
        report_args.target_name = target
        return report_args

    def _image_args(self, build_dir: Path):
        """'membrowse report' arguments for one image, and its Kconfig."""
        zephyr_dir = build_dir / 'zephyr'
        dot_config = zephyr_dir / '.config'
        if not dot_config.is_file():
            self.die(f'{dot_config} not found; is the build complete?')
        config = read_kconfig(dot_config)
        if config.get('CONFIG_ARCH_POSIX') == 'y':
            self.die('native (POSIX) builds have no target memory to report')

        name = config.get('CONFIG_KERNEL_BIN_NAME', 'zephyr')
        elf = zephyr_dir / f'{name}.elf'
        if not elf.is_file():
            self.die(f'{elf} not found; is the build complete?')
        image_args: List[str] = [str(elf)]

        linker_script = zephyr_dir / 'linker.cmd'
        if not linker_script.is_file():
            self.wrn(f'{linker_script} not found; reporting without memory regions')
        elif re.search(r'\s', str(linker_script)):
            # 'membrowse report' takes a space-separated list of scripts
            self.die(f'build directories with spaces are not supported: {build_dir}')
        else:
            image_args.append(str(linker_script))

        map_file = zephyr_dir / f'{name}.map'
        if map_file.is_file():
            image_args += ['--map-file', str(map_file)]
        return image_args, config
