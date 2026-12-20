"""Coverage tests for heatmap font resolution, norm bounds and missing matplotlib."""

from __future__ import annotations

import dataclasses
import sys
from types import SimpleNamespace

import matplotlib
import matplotlib.axes
import matplotlib.colors
import pytest

from hft_platform.reports import heatmap
from hft_platform.reports.heatmap import generate_heatmap
from hft_platform.reports.models import Bar5m, FlowBar, SessionData

TITLE_STYLE = heatmap._resolve_title_style
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CJK_STYLE = ({"day": "日", "night": "夜"}, "DejaVu Sans", "流向熱力圖")
ASCII_STYLE = ({"day": "Day", "night": "Night"}, None, "Flow Heatmap")


@pytest.fixture(autouse=True)
def _fresh_title_style_cache():
    TITLE_STYLE.cache_clear()
    yield
    TITLE_STYLE.cache_clear()


def _session(ud_ratios: list[float], session: str = "day") -> SessionData:
    flow = [
        FlowBar(
            ts=f"2026-03-27 09:{i * 5:02d}:00",
            ticks=10,
            total_vol=100 + i,
            uptick_vol=60,
            downtick_vol=40,
            flat_vol=0,
            ud_ratio=ratio,
            net_flow=20,
        )
        for i, ratio in enumerate(ud_ratios)
    ]
    bars = [
        Bar5m(
            ts=f"2026-03-27 09:{i * 5:02d}:00",
            open=205_000_000,
            high=205_200_000,
            low=204_800_000,
            close=205_100_000,
            volume=100,
            ticks=10,
        )
        for i in range(len(ud_ratios))
    ]
    return SessionData(
        session=session,
        symbol="TXFD6",
        date="2026-03-27",
        open=205_000_000,
        high=205_200_000,
        low=204_800_000,
        close=205_100_000,
        volume=300,
        tick_count=100,
        bars_5m=bars,
        flow_5m=flow,
        large_trades=[],
        spread_dist={},
        depth_imbalance=[],
    )


@pytest.fixture
def norm_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, float]]:
    calls: list[dict[str, float]] = []
    real = matplotlib.colors.TwoSlopeNorm

    def _spy(**kwargs: float):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(matplotlib.colors, "TwoSlopeNorm", _spy)
    return calls


@pytest.fixture
def plot_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    recorded: list[dict[str, object]] = []
    real = matplotlib.axes.Axes.plot

    def _spy(self, *args, **kwargs):
        recorded.append(kwargs)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(matplotlib.axes.Axes, "plot", _spy)
    return recorded


class _TruthyButEmpty(list):
    """A bar series that reports truthy yet yields nothing when iterated."""

    def __bool__(self) -> bool:
        return True


@pytest.fixture
def titles(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    recorded: list[tuple[str, dict[str, object]]] = []
    real = matplotlib.axes.Axes.set_title

    def _spy(self, label, *args, **kwargs):
        recorded.append((label, kwargs))
        return real(self, label, *args, **kwargs)

    monkeypatch.setattr(matplotlib.axes.Axes, "set_title", _spy)
    return recorded


def test_title_style_without_matplotlib_falls_back_to_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "matplotlib", None)

    assert heatmap._resolve_title_style() == ASCII_STYLE


def test_title_style_uses_installed_cjk_font(monkeypatch: pytest.MonkeyPatch) -> None:
    from matplotlib import font_manager

    monkeypatch.setattr(font_manager.fontManager, "ttflist", [SimpleNamespace(name="SimHei")])

    labels, font, suffix = heatmap._resolve_title_style()

    assert labels == {"day": "日", "night": "夜"}
    assert font == "SimHei"
    assert suffix == "流向熱力圖"


def test_title_style_prefers_earlier_candidate_over_later_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from matplotlib import font_manager

    installed = [SimpleNamespace(name="SimHei"), SimpleNamespace(name="Noto Sans CJK SC")]
    monkeypatch.setattr(font_manager.fontManager, "ttflist", installed)

    assert heatmap._resolve_title_style()[1] == "Noto Sans CJK SC"


def test_title_style_ignores_unknown_fonts(monkeypatch: pytest.MonkeyPatch) -> None:
    from matplotlib import font_manager

    monkeypatch.setattr(font_manager.fontManager, "ttflist", [SimpleNamespace(name="DejaVu Sans")])

    assert heatmap._resolve_title_style() == ASCII_STYLE


@pytest.mark.filterwarnings("ignore:Glyph")
def test_cjk_title_font_is_applied_to_the_figure_title(
    monkeypatch: pytest.MonkeyPatch, titles: list[tuple[str, dict[str, object]]]
) -> None:
    monkeypatch.setattr(heatmap, "_resolve_title_style", lambda: CJK_STYLE)

    result = generate_heatmap(_session([1.2, 0.8, 1.0]))

    assert result is not None and result.startswith(PNG_MAGIC)
    assert titles == [("TXFD6 日盤 2026-03-27 流向熱力圖", {"fontname": "DejaVu Sans"})]


def test_ascii_title_has_no_font_override(
    monkeypatch: pytest.MonkeyPatch, titles: list[tuple[str, dict[str, object]]]
) -> None:
    monkeypatch.setattr(heatmap, "_resolve_title_style", lambda: ASCII_STYLE)

    generate_heatmap(_session([1.2, 0.8, 1.0], session="night"))

    assert titles == [("TXFD6 Night 2026-03-27 Flow Heatmap", {})]


@pytest.mark.parametrize(
    ("ud_ratios", "expected_vmin", "expected_vmax"),
    [
        ([1.2, 1.4, 1.6], 0.5, 1.6),
        ([0.6, 0.8, 0.9], 0.6, 1.5),
        ([1.0, 1.0, 1.0], 0.5, 1.5),
        ([0.7, 1.0, 1.3], 0.7, 1.3),
    ],
    ids=["all-bullish", "all-bearish", "all-neutral", "straddling"],
)
def test_color_norm_bounds_always_straddle_neutral(
    norm_calls: list[dict[str, float]], ud_ratios: list[float], expected_vmin: float, expected_vmax: float
) -> None:
    result = generate_heatmap(_session(ud_ratios))

    assert result is not None and result.startswith(PNG_MAGIC)
    assert norm_calls == [{"vmin": expected_vmin, "vcenter": 1.0, "vmax": expected_vmax}]


def test_generate_heatmap_without_matplotlib_returns_none_and_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(heatmap, "logger", SimpleNamespace(warning=lambda msg, **kw: warnings.append(msg)))
    monkeypatch.setitem(sys.modules, "matplotlib", None)

    assert generate_heatmap(_session([1.2, 0.8, 1.0])) is None
    assert warnings == ["matplotlib not installed; skipping heatmap generation"]


@pytest.mark.parametrize("empty_field", ["flow_5m", "bars_5m"])
def test_generate_heatmap_returns_none_when_either_series_is_empty(empty_field: str) -> None:
    sd = dataclasses.replace(_session([1.2, 0.8, 1.0]), **{empty_field: []})

    assert generate_heatmap(sd) is None


def test_price_line_is_drawn_once_from_bar_mid_prices(plot_calls: list[dict[str, object]]) -> None:
    generate_heatmap(_session([1.2, 0.8, 1.0]))

    assert len(plot_calls) == 1
    assert plot_calls[0]["color"] == "royalblue"
    assert plot_calls[0]["label"] == "Mid Price"


def test_price_line_is_skipped_when_bar_series_yields_no_points(plot_calls: list[dict[str, object]]) -> None:
    sd = dataclasses.replace(_session([1.2, 0.8, 1.0]), bars_5m=_TruthyButEmpty())

    result = generate_heatmap(sd)

    assert result is not None and result.startswith(PNG_MAGIC)
    assert plot_calls == []
