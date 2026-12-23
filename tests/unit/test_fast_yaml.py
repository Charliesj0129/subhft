"""The C parser used in tests reads our configuration exactly like yaml.safe_load, and errors stay the same."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests import fast_yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = sorted(path for path in (ROOT / "config").rglob("*.yaml") if path.stat().st_size < 100_000)
TRICKY = """
number: 010
octal: 0o10
date: 2026-12-23
time: 12:30:45
yes_word: yes
off_word: off
none: ~
float: 1e3
exponent: 1.0e+3
big: 1_000_000
text: "0123"
merge: &base {a: 1, b: .inf}
child: {<<: *base, b: -.5}
folded: >
  one
  two
code: 00679B
"""


def _typed(value):
    if isinstance(value, dict):
        return {(type(k), k): _typed(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_typed(v) for v in value]
    return type(value), repr(value)


def test_tricky_values_keep_their_types():
    assert _typed(fast_yaml.safe_load(TRICKY)) == _typed(fast_yaml._python_safe_load(TRICKY))


def test_every_small_config_file_is_read_the_same():
    assert len(CONFIGS) >= 10
    for path in CONFIGS:
        text = path.read_text(encoding="utf-8")
        assert _typed(fast_yaml.safe_load(text)) == _typed(fast_yaml._python_safe_load(text)), path


@pytest.mark.parametrize("broken", ["a: [1, 2", "a: b: c", "\tx: 1", "a: !!python/object:os.system {}"])
def test_a_broken_document_raises_the_same_error(broken):
    with pytest.raises(yaml.YAMLError) as python:
        fast_yaml._python_safe_load(broken)
    with pytest.raises(type(python.value)) as fast:
        fast_yaml.safe_load(broken)
    assert str(fast.value) == str(python.value)


def test_tests_use_the_fast_parser_where_it_is_available():
    assert (yaml.safe_load is fast_yaml.safe_load) == bool(yaml.__with_libyaml__)
