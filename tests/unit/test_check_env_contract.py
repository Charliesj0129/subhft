"""The environment contract catches the two recorded deploys that lost a variable."""

from __future__ import annotations

import functools
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_env_contract", ROOT / "scripts/check_env_contract.py")
assert _spec and _spec.loader
cec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cec)

COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
_closure, _scan_reads = cec.closure, cec.scan_reads


@functools.cache
def _todays_closure(entries: tuple[str, ...]) -> list[Path]:
    return _closure(ROOT, entries)


@functools.cache
def _todays_reads(files: tuple[Path, ...]) -> tuple[set[str], list[str]]:
    return _scan_reads(ROOT, files)


@pytest.fixture(autouse=True)
def _todays_tree_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading the whole source tree takes seconds, and it does not change while the tests run."""
    monkeypatch.setattr(
        cec,
        "closure",
        lambda root, names: list(_todays_closure(tuple(names))) if root == ROOT else _closure(root, names),
    )
    monkeypatch.setattr(
        cec, "scan_reads", lambda root, files: _copied(root, files) if root == ROOT else _scan_reads(root, files)
    )


def _copied(root: Path, files: list[Path]) -> tuple[set[str], list[str]]:
    reads, unresolved = _todays_reads(tuple(files))
    return set(reads), list(unresolved)


def _findings(tmp_path: Path, document: dict, host: set[str] | None = None) -> list[str]:
    path = tmp_path / "compose.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return cec.evaluate(ROOT, [str(path)], host)[0]


def _copy() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


@pytest.mark.timeout(60)
def test_todays_tree_passes() -> None:
    """It reads every module of every service: about 5 s here, more than the 10 s of CI on a slow runner."""
    assert cec.evaluate(ROOT)[0] == []


def test_incident_20260303_service_environment_replaces_the_shared_clickhouse_keys(tmp_path: Path) -> None:
    document = _copy()
    document["services"]["wal-loader"]["environment"] = [
        "HFT_WAL_LOADER_CONCURRENCY=${HFT_WAL_LOADER_CONCURRENCY:-1}",
        "HFT_INSERT_MAX_RETRIES=${HFT_WAL_INSERT_MAX_RETRIES:-4}",
        "HFT_INSERT_BASE_DELAY_S=${HFT_WAL_INSERT_BASE_DELAY_S:-0.6}",
        "HFT_INSERT_MAX_BACKOFF_S=${HFT_WAL_INSERT_MAX_BACKOFF_S:-8.0}",
    ]
    found = _findings(tmp_path, document)
    for name in ("HFT_CLICKHOUSE_HOST", "HFT_CLICKHOUSE_PORT", "CLICKHOUSE_PASSWORD"):
        assert f"wal-loader: {name} is required and not named in compose" in found


@pytest.mark.parametrize(
    ("entry", "reason"),
    [(None, "not named"), ("HFT_DLQ_ARCHIVE_PATH=${HFT_DLQ_ARCHIVE_PATH}", "passed from the host, no default")],
)
def test_incident_20260821_archive_path_unset_on_the_host(tmp_path: Path, entry: str | None, reason: str) -> None:
    document = _copy()
    env = document["services"]["wal-loader"]["environment"]
    env[:] = [item for item in env if not item.startswith("HFT_DLQ_ARCHIVE_PATH=")] + ([entry] if entry else [])
    assert f"wal-loader: HFT_DLQ_ARCHIVE_PATH is required and {reason} in compose" in _findings(tmp_path, document)


def test_host_names_must_set_a_required_host_variable(tmp_path: Path) -> None:
    names = {"SHIOAJI_API_KEY", "SHIOAJI_SECRET_KEY"}
    found = _findings(tmp_path, COMPOSE, names)
    assert found == ["hft-engine: SHIOAJI_PERSON_ID is required and the host list does not set it"]


@pytest.mark.parametrize(
    ("value", "state"),
    [
        ("x", "set"),
        ("", "empty"),
        ("${A}", "host"),
        ("${A:-}", "host"),
        ("${A:-1}", "set"),
        ("${A:?m}", "set"),
        ("${A:-${B}}", "host"),
        ("$A", "host"),
        ("${A:-$B}", "host"),
        ("$$A", "set"),
        ("${A}/x", "host"),
        ("${A:-/app}/x", "set"),
        ("${A:-${B}}/x", "host"),
        ("${A:?m}/x", "set"),
    ],
)
def test_compose_value_states(value: str, state: str) -> None:
    assert cec._classify(value) == state


def _tree(tmp_path: Path, level: str) -> Path:
    files = {
        "src/pkg/__init__.py": "",
        "src/pkg/main.py": 'import os\nfrom pkg import lazy\nKEY = "OTHER_NAME"\nos.getenv(KEY)\n',
        "src/pkg/lazy.py": 'import os\ndef f(n):\n    os.environ["HFT_X"]\n    os.getenv(n)\n',
        "docker-compose.yml": "services:\n  a:\n    image: hft-platform\n",
        cec.CONTRACT: f'[service.a]\nentry = ["pkg.main"]\n[variables]\nHFT_X = {{ a = "{level}" }}\n',
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_reads_are_found_through_imports_and_constants_and_dynamic_ones_are_listed(tmp_path: Path) -> None:
    findings, unresolved, reads = cec.evaluate(_tree(tmp_path, "optional"))
    assert reads["a"] == {"HFT_X", "OTHER_NAME"}
    assert unresolved == ["src/pkg/lazy.py:4"]
    assert findings == ["a: OTHER_NAME is read and not in the contract"]


def test_update_marks_a_new_read_unclassified_and_it_fails(tmp_path: Path) -> None:
    root = _tree(tmp_path, "required")
    assert cec.main(["--root", str(root), "--update"]) == 1
    findings = cec.evaluate(root)[0]
    assert "a: OTHER_NAME is unclassified; set required, required-host or optional" in findings
    assert "a: HFT_X is required and not named in compose" in findings


def test_missing_contract_is_an_input_error(tmp_path: Path) -> None:
    assert cec.main(["--root", str(tmp_path)]) == 2


def test_order_mode_passed_from_the_host_without_braces(tmp_path: Path) -> None:
    document = _copy()
    env = document["services"]["hft-engine"]["environment"]
    name = "HFT_CLICKHOUSE_ENABLED"  # a required name; the unbraced form has no default
    for value, expected in (("$" + name, True), ("${" + name + ":-1}", False)):
        env[:] = [item for item in env if not item.startswith(f"{name}=")] + [f"{name}={value}"]
        finding = f"hft-engine: {name} is required and passed from the host, no default in compose"
        assert (finding in _findings(tmp_path, document)) is expected


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def _scan(tmp_path: Path, files: dict[str, str]) -> tuple[set[str], list[str]]:
    root = _write(tmp_path, {"src/pkg/__init__.py": "", **files})
    return cec.scan_reads(root, cec.closure(root, ["pkg.main"]))


@pytest.mark.parametrize(
    "body",
    [
        "def f(name):\n    os.getenv(name)\n",
        "def f():\n    for name in seen():\n        os.getenv(name)\n",
        'name = "HFT_X"\nname = built()\nos.getenv(name)\n',
        "class C:\n    def f(self):\n        os.getenv(self.NAME)\n",
    ],
)
def test_a_constant_of_another_module_does_not_hide_a_run_time_name(tmp_path: Path, body: str) -> None:
    other = 'name = "lower"\nNAME = "HFT_OTHER"\n'
    _, unresolved = _scan(
        tmp_path, {"src/pkg/main.py": "import os\nimport pkg.other\n" + body, "src/pkg/other.py": other}
    )
    assert len(unresolved) == 1


def test_a_name_is_resolved_through_its_own_module_class_and_explicit_imports(tmp_path: Path) -> None:
    main = (
        "import os\nimport pkg.other as alias\nfrom pkg import other\nfrom .other import NAME, C\nLOCAL = NAME\n"
        "class D:\n    OWN = 'HFT_OWN'\n    def f(self):\n        os.getenv(self.OWN)\n"
        "os.getenv(LOCAL)\nos.getenv(alias.SECOND)\nos.getenv(other.THIRD)\nos.getenv(C.FOURTH)\n"
    )
    values = 'NAME = "HFT_FIRST"\nSECOND = "HFT_SECOND"\nTHIRD = "HFT_THIRD"\nclass C:\n    FOURTH = "HFT_FOURTH"\n'
    names, unresolved = _scan(tmp_path, {"src/pkg/main.py": main, "src/pkg/other.py": values})
    assert unresolved == []
    assert names >= {"HFT_OWN", "HFT_FIRST", "HFT_SECOND", "HFT_THIRD", "HFT_FOURTH"}


@pytest.mark.parametrize(
    "body",
    [
        "from os import environ\nenviron[n]\n",
        "from os import environ as e\ne.get(n)\n",
        "import os as _os\n_os.getenv(n)\n",
        "from os import getenv as ge\nge(n)\n",
        "import os\nenv = os.environ\nenv[n]\n",
        "import os\ndef f(env=None):\n    env = os.environ if env is None else env\n    n in env\n",
    ],
)
def test_aliases_of_the_environment_are_reads(tmp_path: Path, body: str) -> None:
    _, unresolved = _scan(tmp_path, {"src/pkg/main.py": body})
    assert len(unresolved) == 1


def test_an_ordinary_mapping_is_not_the_environment(tmp_path: Path) -> None:
    body = "import os\ndef f():\n    env = os.environ\ndef g(n):\n    env = {}\n    env[n]\n    os.path.join(n)\n"
    assert _scan(tmp_path, {"src/pkg/main.py": body})[1] == []


def _service(tmp_path: Path, *documents: str, entry: str = "pkg.main", level: str = "required") -> list[str]:
    files = {
        "src/pkg/__init__.py": "",
        "src/pkg/main.py": 'import os\nos.environ["HFT_X"]\n',
        cec.CONTRACT: f'[service.a]\nentry = ["{entry}"]\n[variables]\nHFT_X = {{ a = "{level}" }}\n',
        **{f"compose{i}.yml": text for i, text in enumerate(documents)},
    }
    root = _write(tmp_path, files)
    return cec.evaluate(root, [f"compose{i}.yml" for i in range(len(documents))])[0]


@pytest.mark.parametrize(
    "body",
    [
        'build: .\n    command: ["hft", "run", "sim"]',
        'build: {context: .}\n    command: ["serve"]',
        'image: other\n    command: ["sh", "-lc", "A=1 exec hft run sim"]',
        'image: other\n    entrypoint: ["python", "-m", "hft_platform.main"]',
    ],
)
def test_a_platform_service_is_recognised_by_build_program_or_entrypoint(tmp_path: Path, body: str) -> None:
    base = 'services:\n  a:\n    image: hft-platform\n    command: ["python", "-m", "pkg.main"]\n'
    base += "    environment: [HFT_X=1]\n"
    extra = f"  b:\n    {body}\n  c:\n    image: db\n    command: [client, -d, hft]\n"
    assert _service(tmp_path, base + extra) == [
        "b: compose service runs platform code and the contract neither lists nor skips it"
    ]


def test_an_overlay_command_drops_the_base_prefix(tmp_path: Path) -> None:
    base = 'services:\n  a:\n    image: hft-platform\n    command: ["sh", "-lc", "HFT_X=1 python -m pkg.main"]\n'
    overlay = 'services:\n  a:\n    command: ["python", "-m", "pkg.main"]\n'
    assert _service(tmp_path, base) == []
    assert _service(tmp_path, base, "services:\n  a:\n    restart: always\n") == []
    assert _service(tmp_path, base, overlay) == ["a: HFT_X is required and not named in compose"]


@pytest.mark.parametrize(
    ("command", "entry", "expected"),
    [
        ("python -m pkg.main", "pkg.main", None),
        ("python -u -m pkg.main", "pkg.*", None),
        ("python scripts/run.py", "scripts/run.py", None),
        ("hft run sim", "hft_platform.cli", None),
        ("python -m pkg.other", "pkg.main", "the command runs pkg.other and the contract entry does not name it"),
        (
            "python scripts/run.py",
            "pkg.main",
            "the command runs scripts/run.py and the contract entry does not name it",
        ),
        (
            "sleep infinity",
            "pkg.main",
            "its command runs no module the check can read, so the contract entry is not confirmed",
        ),
    ],
)
def test_the_contract_entry_is_compared_with_the_command(
    tmp_path: Path, command: str, entry: str, expected: str | None
) -> None:
    _write(tmp_path, {"scripts/run.py": "", "src/hft_platform/cli.py": "", "src/pkg/other.py": ""})
    compose = f'services:\n  a:\n    image: hft-platform\n    command: ["sh", "-lc", "{command}"]\n'
    findings = _service(tmp_path, compose, entry=entry, level="optional")
    found = [f for f in findings if "command" in f]
    assert found == ([f"a: {expected}"] if expected else [])


@pytest.mark.parametrize(
    ("value", "fails"),
    [
        ("/app/x", False),
        ('"/app/x"', False),
        ("'/app/x'", False),
        ('""', True),
        ("''", True),
        ("", True),
        ("${HFT_DLQ_ARCHIVE_PATH:-${ARCHIVE_ROOT}}", True),
        ("${HFT_DLQ_ARCHIVE_PATH:-${ARCHIVE_ROOT:-/app/x}}", False),
        ("${ARCHIVE_ROOT}/x", True),
        ("${ARCHIVE_ROOT:-/app}/x", False),
    ],
)
def test_a_quoted_value_in_a_command_is_read(tmp_path: Path, value: str, fails: bool) -> None:
    document = _copy()
    document["services"]["wal-loader"]["command"] = [
        "sh",
        "-lc",
        f"HFT_DLQ_ARCHIVE_PATH={value} python -m hft_platform.recorder.loader",
    ]
    found = [line for line in _findings(tmp_path, document) if "HFT_DLQ_ARCHIVE_PATH" in line]
    assert bool(found) == fails


@pytest.mark.parametrize(
    ("value", "names"),
    [("${A:-${B}}", {"A", "B"}), ("${A}/${B:-x}", {"A", "B"}), ("$A", {"A"}), ("$$A", set()), ("$${A}", set())],
)
def test_every_host_variable_of_a_value_is_known(value: str, names: set[str]) -> None:
    assert cec._sources(value) == names
