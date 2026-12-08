"""Tests for the 'west membrowse' extension command and its module files."""

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

from membrowse.utils.version import package_version

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(name='cmd', scope='module')
def fixture_cmd():
    """The extension command's module, loaded from its file like west does."""
    pytest.importorskip('west')
    spec = importlib.util.spec_from_file_location(
        'membrowse_cmd', ROOT / 'scripts' / 'west_commands' / 'membrowse_cmd.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_image(build_dir, config, files=('zephyr.elf', 'linker.cmd', 'zephyr.map')):
    zephyr_dir = build_dir / 'zephyr'
    zephyr_dir.mkdir(parents=True)
    (zephyr_dir / '.config').write_text(config, encoding='utf-8')
    for name in files:
        (zephyr_dir / name).touch()
    return zephyr_dir


def test_requirements_match_pyproject():
    """west installs zephyr/requirements.txt, pip installs pyproject's list."""
    pyproject = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    block = re.search(r'^dependencies = \[\n(.*?)^\]', pyproject,
                      re.MULTILINE | re.DOTALL).group(1)
    requirements = (ROOT / 'zephyr' / 'requirements.txt').read_text(encoding='utf-8')
    assert re.findall(r'"([^"]+)"', block) == [
        line for line in requirements.splitlines() if not line.startswith('#')]


def test_version_comes_from_the_checkout():
    """A west module is not pip-installed, so there is no package metadata."""
    pyproject = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    assert f'\nversion = "{package_version()}"\n' in pyproject


@pytest.mark.parametrize('config, expected', [
    ({'CONFIG_BOARD_TARGET': 'nrf52840dk/nrf52840'}, 'nrf52840dk_nrf52840'),
    ({'CONFIG_BOARD_TARGET': 'nrf9160dk@0.14.0/nrf9160/ns'},
     'nrf9160dk_0.14.0_nrf9160_ns'),
    ({'CONFIG_BOARD': 'nucleo_f401re'}, 'nucleo_f401re'),
])
def test_default_target_name(cmd, config, expected):
    """The target name is the board target without '/' and '@'."""
    assert cmd.default_target_name(config) == expected


def test_image_args_follow_kernel_bin_name(cmd, tmp_path):
    """CONFIG_KERNEL_BIN_NAME names the ELF and the map file."""
    zephyr_dir = _make_image(
        tmp_path, '# comment\nCONFIG_KERNEL_BIN_NAME="app"\n',
        ('app.elf', 'linker.cmd', 'app.map'))
    args, _ = cmd.MemBrowse()._image_args(tmp_path)  # pylint: disable=protected-access
    assert args == [str(zephyr_dir / 'app.elf'), str(zephyr_dir / 'linker.cmd'),
                    '--map-file', str(zephyr_dir / 'app.map')]


@pytest.mark.parametrize('config, files, message', [
    ('CONFIG_ARCH_POSIX=y\n', ('zephyr.elf',), 'native'),
    ('CONFIG_ARM=y\n', (), 'zephyr.elf not found'),
])
def test_unusable_image_is_an_error(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        cmd, tmp_path, monkeypatch, config, files, message):
    """Native builds and builds without an ELF stop the command."""
    def die(_self, text):
        raise SystemExit(text)

    # The real die() needs a west workspace's configuration
    monkeypatch.setattr(cmd.MemBrowse, 'die', die)
    _make_image(tmp_path, config, files)
    with pytest.raises(SystemExit, match=message):
        cmd.MemBrowse()._image_args(tmp_path)  # pylint: disable=protected-access


def test_git_repository_is_the_applications(cmd, tmp_path, monkeypatch):
    """Git commands run outside the repository still describe the application."""
    # setenv first, so that monkeypatch also removes what the command sets
    for name in ('GIT_DIR', 'GIT_WORK_TREE'):
        monkeypatch.setenv(name, '')
        monkeypatch.delenv(name)
    app = tmp_path / 'repo' / 'app'
    app.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(app.parent)], check=True)
    build = tmp_path / 'build'
    build.mkdir()
    (build / 'CMakeCache.txt').write_text(
        f'APPLICATION_SOURCE_DIR:PATH={app}\n', encoding='utf-8')

    cmd.use_git_repository_of(cmd.application_source_dir(build))

    assert Path(os.environ['GIT_DIR']).samefile(app.parent / '.git')
    assert Path(os.environ['GIT_WORK_TREE']).samefile(app.parent)
