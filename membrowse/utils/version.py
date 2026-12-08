"""Version of the running membrowse package."""

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def package_version() -> str:
    """Return the membrowse version.

    In a source checkout it comes from pyproject.toml: the package may not be
    installed at all (a west module), or another version of it may be.
    """
    pyproject = Path(__file__).resolve().parents[2] / 'pyproject.toml'
    if pyproject.is_file():
        match = re.search(r'^name = "membrowse"\nversion = "([^"]+)"$',
                          pyproject.read_text(encoding='utf-8'), re.MULTILINE)
        if match:
            return match.group(1)
    try:
        return version('membrowse')
    except PackageNotFoundError:
        return '0.0.0'
