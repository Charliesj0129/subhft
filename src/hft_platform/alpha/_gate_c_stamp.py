"""What Gate C stamps on a run: the RunStamp wrapper and the maker lane's engine settings and trading days.

Split from ``_gate_c`` (file size); ``_gate_c`` imports these names, so they are still reachable there.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

from hft_platform.alpha._validation_types import ValidationConfig
from hft_platform.alpha.provenance import build_run_stamp, data_reads_record, invocation_record


def _run_stamp(
    data_paths: list[str],
    config_hash: str,
    config: ValidationConfig,
    *,
    calibration: str | None = None,
    protocol_sha256: str | None = None,
    engine: dict[str, Any] | None = None,
    data_reads: Any = None,
) -> dict[str, Any]:
    """The run's stamp. ``engine`` is the engine settings actually used; ``data_reads`` the reader's
    provenance of every database window read (None when the engine read files only)."""
    profile = getattr(config, "profile", None)
    return build_run_stamp(
        data_paths=data_paths,
        config_hash=config_hash,
        profile=getattr(profile, "name", None),
        mode=str(getattr(config, "run_mode", "exploratory")),
        protocol_sha256=protocol_sha256,
        calibration=calibration,
        invocation=invocation_record(config, engine=engine) if is_dataclass(config) else None,
        data_reads=data_reads_record(data_reads) if data_reads is not None else None,
    )


def _maker_engine_settings(
    *,
    instrument: str,
    fill_model: Any,
    queue_fraction: float,
    cost_model: Any,
    latency_profile: str,
    latency: Any,
    roll: Any,
    days: list[str],
) -> dict[str, Any]:
    """The settings the maker lane hands its engine, as plain values. Its hash is the run's config hash.

    MakerEngine reports no config hash, so the settings handed to it are the run's configuration.

    Covered here: instrument, fill and cost model with their numbers, the latency profile by name
    and by value, the roll protocol and the trading days run. Not here: the strategy's parameters
    and the engine's defaults (code, covered by the stamp's module hashes) and the ClickHouse
    endpoint (environment; the reads' content hashes say what it returned).
    """
    return {
        "engine": "maker_engine",
        "instrument": instrument,
        "pipeline_mode": "strict",
        "fill_model": str(getattr(fill_model, "label", fill_model)),
        "queue_fraction": float(queue_fraction),
        "cost_model": str(getattr(cost_model, "label", cost_model)),
        "latency_profile": str(latency_profile),
        "latency": asdict(latency) if is_dataclass(latency) and not isinstance(latency, type) else None,
        "roll": roll,
        "days": list(days),
    }


def _pinned_days(config: ValidationConfig, available: list[str]) -> tuple[list[str], list[str]]:
    """``(days to run, pinned days the source does not hold)``; every available day when nothing is pinned.

    The days to run keep the source's order and each appears once, however the pin lists them:
    a pin says which days, never in which order or how often.

    The trading days are fixed before the engine runs and recorded with the run, so a rerun can be given the same
    days (``config.maker_days``) instead of whatever the source holds by then. A pinned day the source does not
    hold makes the run INVALID.
    """
    pinned = getattr(config, "maker_days", None)
    if pinned is None:
        return list(available), []
    wanted = list(dict.fromkeys(str(day) for day in pinned))
    held = set(available)
    keep = set(wanted)
    return [day for day in available if day in keep], [day for day in wanted if day not in held]
