"""Checks on the actions' metadata files that GitHub only reports at run time.

Read as text: PyYAML is not a dependency.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ACTIONS = sorted([ROOT / 'action.yml', *ROOT.glob('*/action.yml')])
ACTION_IDS = [str(p.relative_to(ROOT)) for p in ACTIONS]

_DESCRIPTION = re.compile(r'^(\s*)description:\s*(.*)$')


def _descriptions(text):
    """(line number, text) of every description, block scalars included."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        match = _DESCRIPTION.match(lines[i])
        if not match:
            i += 1
            continue
        indent, value = len(match.group(1)), match.group(2)
        start, body = i + 1, [value]
        i += 1
        if value.strip() in ('|', '>', '|-', '>-', '|+', '>+'):
            while i < len(lines) and (not lines[i].strip()
                                      or len(lines[i]) - len(lines[i].lstrip()) > indent):
                body.append(lines[i])
                i += 1
        yield start, '\n'.join(body)


def test_every_action_is_checked():
    """The glob finds all four actions."""
    assert len(ACTIONS) == 4


@pytest.mark.parametrize('action', ACTIONS, ids=ACTION_IDS)
def test_descriptions_hold_no_expressions(action):
    """GitHub evaluates `${{ }}` in descriptions, where no context exists, and
    fails every job using the action at "Set up job" (v1.2.16, #191)."""
    found = [line for line, body in _descriptions(action.read_text(encoding='utf-8'))
             if '${{' in body]
    assert not found, f"expression in the description at line(s) {found}"


@pytest.mark.parametrize('action', ACTIONS, ids=ACTION_IDS)
def test_no_bash4_only_syntax(action):
    """macOS runners run `shell: bash` steps with /bin/bash 3.2, which rejects
    case modification (`${VAR,,}`), associative arrays and mapfile."""
    bash4 = re.compile(r'\$\{\w+(,,?|\^\^?)\}|\bmapfile\b|\breadarray\b|declare -A')
    found = [n for n, line in enumerate(action.read_text(encoding='utf-8').splitlines(), 1)
             if bash4.search(line)]
    assert not found, f"bash 4 syntax at line(s) {found}"


_SINGLE_QUOTED = re.compile(r"^\s*(?:- )?[\w-]+:\s*'(.*)'\s*$")


@pytest.mark.parametrize('action', ACTIONS, ids=ACTION_IDS)
def test_single_quoted_values_escape_their_quotes(action):
    """A single-quoted YAML value writes a quote as '' ("region''s"); a lone
    one ends the value, and GitHub then cannot load the action at all."""
    found = []
    for n, line in enumerate(action.read_text(encoding='utf-8').splitlines(), 1):
        match = _SINGLE_QUOTED.match(line)
        if match and "'" in match.group(1).replace("''", ''):
            found.append(n)
    assert not found, f"unescaped quote in a single-quoted value at line(s) {found}"
