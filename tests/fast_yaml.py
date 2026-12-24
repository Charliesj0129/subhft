"""Parse YAML in tests with libyaml, the C parser that ships with PyYAML.

The pure Python parser behind yaml.safe_load took 74% of the time of the risk tests: every engine reads config/symbols.yaml
several times. The C parser feeds the same resolver and constructor. Only the wording of error messages differs, so an
unreadable document is given to the Python parser, which raises its own error.
"""

from __future__ import annotations

import yaml

_python_safe_load = yaml.safe_load


def safe_load(stream):
    text = stream.read() if hasattr(stream, "read") else stream
    try:
        return yaml.load(text, Loader=yaml.CSafeLoader)
    except yaml.YAMLError:
        return _python_safe_load(text)


def install() -> None:
    if yaml.__with_libyaml__:
        yaml.safe_load = safe_load
