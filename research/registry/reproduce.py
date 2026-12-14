"""Compare two sealed research runs, and rerun a sealed run to record whether it reproduced (ADR-005 section 6).

A result is only evidence if somebody else, or the same person later, can get it
again. ``evidence reproduce`` reruns a sealed run from the invocation its RunStamp
recorded and compares the rerun with it field by field. The comparison first asks
whether the *inputs* are the same (code, config, data, libraries, rules), because
the two ways a difference can arise mean different things:

``REPRODUCED``
    same inputs, same results.
``NOT_REPRODUCED``
    same inputs, a result differs: the run depends on something the stamp does
    not record.
``INPUTS_CHANGED``
    an input differs, so the comparison says nothing about reproducibility.

An input group a stamp did not record is ``None`` in ``input_identity`` and listed
as unrecorded; it never counts as "the same". Fields that legitimately differ
between two runs of the same inputs are listed in ``MASKED_PATHS`` with the reason;
nothing else is masked. A field that turns out to be volatile is added there, with
its reason, in a later change.

``reproduce`` appends one event to ``ledger/reproductions.jsonl`` and nothing else;
a refusal appends nothing. The event never derives a status, and the rerun itself
appends no verdict event (``alpha.validation``): it is the same look repeated. A
rerun runs on the commit the original used; a run on other code is a new evaluation
and goes through the pipeline, after which ``evidence compare`` can set the two side
by side.
"""

from __future__ import annotations

import dataclasses
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from hft_platform.alpha import provenance
from hft_platform.alpha._validation_types import RERUN_FREE_CONFIG_KEYS, ValidationConfig
from hft_platform.alpha.evidence import MANIFEST_NAME, EvidenceWriter, GovernedRunRefused, is_sealed

# Config keys left out of the config identity: the ones a rerun may differ in, defined once
# next to ``ValidationConfig`` (``RERUN_FREE_CONFIG_KEYS``, with the reason for each) and
# checked by ``validation._rerun_refusals`` before a rerun is allowed to start.
VOLATILE_CONFIG_KEYS: tuple[str, ...] = RERUN_FREE_CONFIG_KEYS

# Path pattern -> why the field may differ between two runs of the same inputs. A pattern
# matches the path equal to it and every path below it (``a.b`` masks ``a.b``, ``a.b.c``,
# ``a.b[0]``). Nothing else is masked.
MASKED_PATHS: dict[str, str] = {
    "backtest_report.details.run_id": "a new id per run",
    "backtest_report.details.scorecard_path": "contains the run id",
    "backtest_report.details.experiment_meta_path": "contains the run id",
    "backtest_report.details.holdout_access": "counts earlier reads of the same holdout; grows by design",
    "scorecard.correlation_pool_max": "depends on the other runs in the evidence root",
}

INPUT_GROUPS: tuple[str, ...] = ("code", "config", "data", "libraries", "rules")
MAX_EVENT_DIFFERENCES = 50
_REPR_LIMIT = 120
_RUN_FILES = ("meta.json", "backtest_report.json", "scorecard.json")


class ReproduceError(RuntimeError):
    """A run cannot be loaded, compared or rerun; nothing was written."""


@dataclass(frozen=True)
class SealedRun:
    """One sealed ``runs/<run_id>/`` directory, read after its manifest verified."""

    run_id: str
    directory: Path
    alpha_id: str
    stamp: dict[str, Any]
    report: dict[str, Any]
    scorecard: dict[str, Any]
    arrays: dict[str, str]  # sha256 of each ``*.npy`` present, by file name


class _Absent:
    """A key or index present on one side of a comparison only."""

    def __repr__(self) -> str:
        return "<absent>"


_ABSENT = _Absent()


# --- loading ----------------------------------------------------------------------------------------------------


def _run_directory(root: Path, run_id: str) -> Path:
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ReproduceError(f"{run_id!r} is not a run id")
    return Path(root) / "runs" / run_id


def _changed_files(directory: Path) -> list[str]:
    """Files that no longer match the manifest of the sealed ``directory``; an unreadable manifest is itself changed."""
    try:
        return EvidenceWriter.verify(directory)
    except (ValueError, AttributeError):  # not JSON, or not the manifest's shape
        return [MANIFEST_NAME]


def _read_json_object(path: Path, what: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ReproduceError(f"{what}: {path.name} is missing") from exc
    except ValueError as exc:
        raise ReproduceError(f"{what}: {path.name} is not JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise ReproduceError(f"{what}: {path.name} is not a JSON object")
    return payload


def load_run(root: Path, run_id: str) -> SealedRun:
    """Read the sealed run ``run_id`` under ``root``; refuse one that is missing, unsealed or no longer matches."""
    directory = _run_directory(root, run_id)
    if not directory.is_dir():
        raise ReproduceError(f"run {run_id} not found under {Path(root) / 'runs'}")
    if not is_sealed(directory):
        raise ReproduceError(f"run {run_id} is not sealed ({MANIFEST_NAME} missing); only sealed runs are evidence")
    changed = _changed_files(directory)
    if changed:
        raise ReproduceError(f"run {run_id} no longer matches its manifest: {', '.join(changed)}")
    what = f"run {run_id}"
    meta = _read_json_object(directory / _RUN_FILES[0], what)
    report = _read_json_object(directory / _RUN_FILES[1], what)
    scorecard = _read_json_object(directory / _RUN_FILES[2], what)
    manifest = _read_json_object(directory / MANIFEST_NAME, what)
    stamp = meta.get("run_stamp")
    arrays = {
        path.name: provenance.file_sha256(path, cached=False)
        for path in sorted(directory.glob("*.npy"))
        if path.is_file()
    }
    return SealedRun(
        run_id=run_id,
        directory=directory,
        alpha_id=str(meta.get("alpha_id") or manifest.get("alpha_id") or ""),
        stamp=dict(stamp) if isinstance(stamp, Mapping) else {},
        report=report,
        scorecard=scorecard,
        arrays=arrays,
    )


def verify_all(root: Path, run_ids: Sequence[str] | None = None) -> dict[str, list[str]]:
    """Changed files per sealed directory, keyed by its path relative to ``root`` (empty list = intact).

    Without ``run_ids`` every sealed directory under ``runs/`` and ``validations/``
    is checked; with them only ``runs/<id>``, and a missing or unsealed id is refused.
    """
    root = Path(root)
    if not root.is_dir():
        raise ReproduceError(f"no evidence root at {root}")
    directories: list[Path]
    if run_ids:
        directories = []
        for run_id in run_ids:
            directory = _run_directory(root, run_id)
            if not directory.is_dir():
                raise ReproduceError(f"run {run_id} not found under {root / 'runs'}")
            if not is_sealed(directory):
                raise ReproduceError(f"run {run_id} is not sealed ({MANIFEST_NAME} missing)")
            directories.append(directory)
    else:
        manifests = [*root.glob(f"runs/*/{MANIFEST_NAME}"), *root.glob(f"validations/*/*/{MANIFEST_NAME}")]
        directories = sorted(manifest.parent for manifest in manifests)
    return {directory.relative_to(root).as_posix(): _changed_files(directory) for directory in directories}


# --- inputs -----------------------------------------------------------------------------------------------------


def _recorded_config(stamp: Mapping[str, Any]) -> Mapping[str, Any] | None:
    invocation = stamp.get("invocation")
    config = invocation.get("config") if isinstance(invocation, Mapping) else None
    return config if isinstance(config, Mapping) else None


def input_identity(stamp: Mapping[str, Any]) -> dict[str, Any]:
    """What a run's result depends on, one entry per input group; ``None`` = the stamp did not record it."""
    identity: dict[str, Any] = {}

    clean = stamp.get("git_commit") and stamp.get("git_dirty") is False
    identity["code"] = (
        {"git_commit": stamp.get("git_commit"), "modules_sha256": stamp.get("modules_sha256")} if clean else None
    )

    config = _recorded_config(stamp)
    if config is None:
        identity["config"] = None
    else:
        invocation = stamp["invocation"]
        stable = {k: v for k, v in config.items() if k not in VOLATILE_CONFIG_KEYS}
        identity["config"] = {
            "config_hash": stamp.get("config_hash"),
            "config": provenance.canonical_sha256(stable),
            "engine": invocation.get("engine"),
        }

    datasets = stamp.get("datasets") or {}
    reads = stamp.get("data_reads")
    reads = reads if isinstance(reads, Mapping) else None
    if not datasets and (reads is None or reads.get("rows_hashed") is not True):
        identity["data"] = None
    else:
        # The content digest (windows and row hashes), not the digest over the whole read
        # provenance: that one also covers dedup statistics of the context days, which can
        # differ between two runs that were given the same rows.
        identity["data"] = {
            "datasets": dict(datasets),
            "data_reads_content_sha256": reads.get("content_sha256") if reads is not None else None,
        }

    lock = stamp.get("lock_sha256")
    identity["libraries"] = {"engine_versions": stamp.get("engine_versions"), "lock_sha256": lock} if lock else None

    recorded_profile = config.get("profile") if config is not None else None
    profile_sha256 = recorded_profile.get("sha256") if isinstance(recorded_profile, Mapping) else None
    # The profile's content is the rule set. Its name alone does not say what the floors were.
    identity["rules"] = (
        {
            "profile": stamp.get("profile"),
            "profile_sha256": profile_sha256,
            "verdict_rules_version": stamp.get("verdict_rules_version"),
            "protocol_sha256": stamp.get("protocol_sha256"),
            "calibration": stamp.get("calibration"),
        }
        if profile_sha256
        else None
    )
    return identity


def compare_inputs(original: Mapping[str, Any], rerun: Mapping[str, Any]) -> dict[str, list[str]]:
    """Input groups whose values differ, and groups either side did not record.

    A group unrecorded on both sides is ``unrecorded``, not ``changed``; one
    recorded on a single side differs, so it is both.
    """
    groups = list(dict.fromkeys([*original, *rerun]))
    return {
        "changed": [g for g in groups if original.get(g) != rerun.get(g)],
        "unrecorded": [g for g in groups if original.get(g) is None or rerun.get(g) is None],
    }


# --- results ----------------------------------------------------------------------------------------------------


def is_masked(path: str) -> bool:
    """True when ``path`` is a masked path or lies below one."""
    return any(path == pattern or path.startswith((f"{pattern}.", f"{pattern}[")) for pattern in MASKED_PATHS)


def _leaf_equal(original: Any, rerun: Any) -> bool:
    """``==``, except that two NaNs are equal and a bool never equals a number (``True`` vs ``1`` differ)."""
    if isinstance(original, bool) != isinstance(rerun, bool):
        return False
    if isinstance(original, float) and isinstance(rerun, float) and math.isnan(original) and math.isnan(rerun):
        return True
    return bool(original == rerun)


class _Tally:
    def __init__(self) -> None:
        self.n_compared = 0
        self.differences: list[dict[str, str]] = []
        self.masked: list[str] = []

    def leaf(self, path: str, original: Any, rerun: Any) -> None:
        equal = _leaf_equal(original, rerun)
        if is_masked(path):
            if not equal:
                self.masked.append(path)
            return
        self.n_compared += 1
        if not equal:
            self.differences.append(
                {"path": path, "original": repr(original)[:_REPR_LIMIT], "rerun": repr(rerun)[:_REPR_LIMIT]}
            )

    def walk(self, path: str, original: Any, rerun: Any) -> None:
        if isinstance(original, Mapping) and isinstance(rerun, Mapping):
            for key in sorted(set(original) | set(rerun), key=str):
                self.walk(f"{path}.{key}", original.get(key, _ABSENT), rerun.get(key, _ABSENT))
        elif isinstance(original, list) and isinstance(rerun, list):
            for index in range(max(len(original), len(rerun))):
                self.walk(
                    f"{path}[{index}]",
                    original[index] if index < len(original) else _ABSENT,
                    rerun[index] if index < len(rerun) else _ABSENT,
                )
        else:
            self.leaf(path, original, rerun)


def compare_results(original: SealedRun, rerun: SealedRun) -> dict[str, Any]:
    """Compare two runs' reports, scorecards and arrays leaf by leaf, apart from the masked paths.

    Returns ``n_compared`` (unmasked leaves; an array counts as one, by sha256 under
    ``arrays.<file name>``), the ``differences`` and the masked paths that differ.
    """
    tally = _Tally()
    tally.walk("backtest_report", original.report, rerun.report)
    tally.walk("scorecard", original.scorecard, rerun.scorecard)
    for name in sorted(set(original.arrays) | set(rerun.arrays)):
        tally.walk(f"arrays.{name}", original.arrays.get(name, _ABSENT), rerun.arrays.get(name, _ABSENT))
    return {
        "n_compared": tally.n_compared,
        "differences": tally.differences,
        "masked_differences": tally.masked,
    }


def classify(inputs: Mapping[str, Any], results: Mapping[str, Any]) -> str:
    """``INPUTS_CHANGED`` before ``NOT_REPRODUCED`` before ``REPRODUCED``."""
    if inputs["changed"]:
        return "INPUTS_CHANGED"
    if results["differences"]:
        return "NOT_REPRODUCED"
    return "REPRODUCED"


def _stored_verdict(run: SealedRun) -> str | None:
    """The Gate C verdict the run's report stored, as written; None when it stored none."""
    details = run.report.get("details")
    verdict = details.get("verdict") if isinstance(details, Mapping) else None
    value = verdict.get("verdict") if isinstance(verdict, Mapping) else None
    return str(value) if value is not None else None


def reproduction_event(original: SealedRun, rerun: SealedRun) -> dict[str, Any]:
    """The ledger event for ``rerun`` compared with the sealed run ``original`` it repeats.

    It carries both stored Gate C verdicts: a rerun appends no verdict event, so this
    is where what it found is recorded.
    """
    inputs = compare_inputs(input_identity(original.stamp), input_identity(rerun.stamp))
    results = compare_results(original, rerun)
    return {
        "alpha_id": original.alpha_id,
        "original_run_id": original.run_id,
        "rerun_run_id": rerun.run_id,
        "outcome": classify(inputs, results),
        "original_verdict": _stored_verdict(original),
        "rerun_verdict": _stored_verdict(rerun),
        "inputs_changed": inputs["changed"],
        "inputs_unrecorded": inputs["unrecorded"],
        "n_compared": results["n_compared"],
        "n_differences": len(results["differences"]),
        "differences": results["differences"][:MAX_EVENT_DIFFERENCES],
        "masked_differences": results["masked_differences"],
        "masked_paths": sorted(MASKED_PATHS),
    }


# --- rerun ------------------------------------------------------------------------------------------------------


def _default_load_profile(name: str) -> Any:
    # Imported here: it pulls in the whole pipeline, which only a rerun needs.
    from research.pipeline import _load_pipeline_profile

    return _load_pipeline_profile(name)


def _profile_sha256(profile: Any) -> str | None:
    """The sha256 ``provenance.config_record`` records for ``profile``; None for one that is not a dataclass."""
    is_instance = dataclasses.is_dataclass(profile) and not isinstance(profile, type)
    return provenance.canonical_sha256(dataclasses.asdict(profile)) if is_instance else None


def _tuple_field_names(config_type: type) -> frozenset[str]:
    """The dataclass fields declared as a tuple: by default value, or by annotation (``tuple[str, ...] | None``)."""
    hints = get_type_hints(config_type)
    names: set[str] = set()
    for f in dataclasses.fields(config_type):
        hint = hints.get(f.name)
        origins = {get_origin(part) or part for part in (hint, *get_args(hint))}
        if tuple in origins or isinstance(f.default, tuple):
            names.add(f.name)
    return frozenset(names)


def rebuild_config(
    stamp: Mapping[str, Any],
    *,
    reproduces: str,
    experiments_dir: str,
    project_root: str,
    load_profile: Callable[[str], Any] | None = None,
) -> ValidationConfig:
    """The ``ValidationConfig`` a stamp's invocation recorded, set to rerun in governed mode.

    ``project_root``, ``experiments_dir`` and ``reproduces`` come from the arguments,
    ``run_mode`` is forced to ``governed``, and ``maker_days`` is pinned to the trading
    days the original's engine settings recorded, so the rerun reads the same days and
    not whatever the source holds by now; engine settings without days are refused (a
    run with no engine settings, the taker lane, has no days to pin). A field the current ``ValidationConfig``
    does not have means a newer version wrote the record, and a profile that loads to
    other content than the recorded sha256 is a different rule set: both are refused.
    """
    record = _recorded_config(stamp)
    if record is None:
        raise ReproduceError("the stamp records no validation config")
    fields = {f.name: f for f in dataclasses.fields(ValidationConfig)}
    unknown = sorted(set(record) - set(fields))
    if unknown:
        raise ReproduceError(
            f"the config record has fields this ValidationConfig lacks: {', '.join(unknown)} "
            "(written by a newer version)"
        )
    overrides: dict[str, Any] = {
        "project_root": project_root,
        "experiments_dir": experiments_dir,
        "reproduces": reproduces,
        "run_mode": "governed",
    }
    invocation = stamp.get("invocation")
    engine = invocation.get("engine") if isinstance(invocation, Mapping) else None
    days = engine.get("days") if isinstance(engine, Mapping) else None
    if isinstance(days, list):
        overrides["maker_days"] = tuple(str(day) for day in days)
    elif isinstance(engine, Mapping):
        # A maker run stamped before the days were recorded: unpinned, the rerun would read
        # whatever the source holds today and still call itself the same evaluation.
        raise ReproduceError("the stamp records engine settings without the trading days the run used")
    tuples = _tuple_field_names(ValidationConfig)
    kwargs: dict[str, Any] = {}
    for name, value in record.items():
        if name == "profile" or name in overrides:
            continue
        # JSON has no tuples: restore them where the config declares one.
        kwargs[name] = tuple(value) if isinstance(value, list) and name in tuples else value
    required = [
        name
        for name, f in fields.items()
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING and name not in overrides
    ]
    missing = [name for name in required if name not in kwargs]
    if missing:
        raise ReproduceError(f"the config record lacks {', '.join(missing)}")
    return ValidationConfig(profile=_load_recorded_profile(record.get("profile"), load_profile), **kwargs, **overrides)


def _load_recorded_profile(recorded: Any, load_profile: Callable[[str], Any] | None) -> Any:
    if recorded is None:
        return None
    name = recorded.get("name") if isinstance(recorded, Mapping) else None
    digest = recorded.get("sha256") if isinstance(recorded, Mapping) else None
    if not name or not digest:
        raise ReproduceError(f"the config record's profile is incomplete: {recorded!r}")
    try:
        profile = (load_profile or _default_load_profile)(str(name))
    except (OSError, ValueError) as exc:
        raise ReproduceError(f"profile {name!r} cannot be loaded: {exc}") from exc
    if _profile_sha256(profile) != digest:
        raise ReproduceError(f"profile {name!r} no longer has the content the run used (sha256 differs)")
    return profile


def _default_runner(config: ValidationConfig) -> Any:
    # Imported here: heavy, and only a rerun needs it.
    from hft_platform.alpha.validation import run_alpha_validation
    from research.backtest.gate_c_runtime import build_gate_c_runtime

    return run_alpha_validation(config, gate_c_runtime=build_gate_c_runtime())


def reproduce(
    run_id: str,
    *,
    root: Path,
    project_root: Path,
    runner: Callable[[ValidationConfig], Any] | None = None,
    git: Callable[[Path], tuple[str | None, bool | None]] | None = None,
) -> dict[str, Any]:
    """Rerun the sealed run ``run_id`` from its recorded invocation and append the comparison to the ledger.

    Refuses (``ReproduceError``, nothing appended) when the run recorded no
    invocation, when ``project_root`` is dirty or its commit unknown, when its commit
    is not the one the run used (a run on other code is a new evaluation, not a
    rerun), or when the rerun does not end in a sealed run. Returns the ledger
    record as written.
    """
    root = Path(root)
    original = load_run(root, run_id)
    if not isinstance(original.stamp.get("invocation"), Mapping):
        raise ReproduceError(f"run {run_id} did not record its invocation; it cannot be rerun mechanically")

    commit, dirty = (git or provenance.git_state)(Path(project_root))
    if commit is None or dirty is None:
        raise ReproduceError(f"the state of {project_root} is unknown (git cannot say); a rerun needs a clean tree")
    if dirty:
        raise ReproduceError(f"{project_root} has uncommitted changes; a rerun needs a clean tree")
    recorded_commit = original.stamp.get("git_commit")
    if commit != recorded_commit:
        raise ReproduceError(
            f"{project_root} is at {commit} but run {run_id} used {recorded_commit}; check that commit out. "
            "A run on other code is a new evaluation: run the pipeline, then `evidence compare` the two runs"
        )

    config = rebuild_config(
        original.stamp, reproduces=run_id, experiments_dir=str(root), project_root=str(project_root)
    )
    try:
        result = (runner or _default_runner)(config)
    except GovernedRunRefused as exc:
        raise ReproduceError(f"the rerun was refused: {exc}") from exc
    rerun_id = getattr(result, "run_id", None)
    if not rerun_id or not is_sealed(_run_directory(root, str(rerun_id))):
        raise ReproduceError("the rerun produced no sealed Gate C run")
    if rerun_id == run_id:
        raise ReproduceError(f"the rerun reused run id {run_id}; a run cannot reproduce itself")

    event = reproduction_event(original, load_run(root, str(rerun_id)))
    return EvidenceWriter(root).append_reproduction(event)
