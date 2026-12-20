"""Coverage tests for pipeline debug logging of unknown message part kinds."""

from __future__ import annotations

import pytest

from hft_platform.reports import pipeline
from hft_platform.reports.models import ComposedReport, MessagePart


class _RecordingLog:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, level: str):
        def _record(event: str, **fields: object) -> None:
            self.events.append((level, event, fields))

        return _record


@pytest.mark.asyncio
async def test_debug_run_logs_text_and_image_parts_but_skips_unknown_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    composed = ComposedReport(
        messages=[
            MessagePart(kind="text", content="hello", min_tier="free"),
            MessagePart(kind="sticker", content="ignored"),
            MessagePart(kind="image", content="", image=b"\x89PNG", caption="chart", min_tier="pro"),
        ]
    )
    log = _RecordingLog()
    monkeypatch.setattr(pipeline, "_log", log)
    monkeypatch.setattr(pipeline, "build_report", lambda session, date: composed)

    await pipeline.run_pipeline("day", "2026-03-27", dry_run=True, debug=True)

    debug_events = [(event, fields) for level, event, fields in log.events if level == "debug"]
    assert debug_events == [
        ("report_debug_start", {"parts": 3}),
        ("report_part", {"part": 1, "tier": "free", "chars": 5}),
        ("report_image_part", {"part": 3, "tier": "pro", "bytes": 4, "caption": "chart"}),
    ]
    assert ("info", "report_pipeline_dry_run_complete", {}) in log.events
