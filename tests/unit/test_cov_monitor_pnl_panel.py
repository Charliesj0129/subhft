"""Cost attribution section builder."""

from __future__ import annotations

from hft_platform.monitor._pnl_panel import CostPanelData, build_cost_section, render_cost_table


def test_build_cost_section_prepends_header_and_keeps_lines_in_order():
    lines = ["a", "b"]

    section = build_cost_section(lines, 120)

    assert section == ["Cost Attribution:", "a", "b"]
    assert lines == ["a", "b"]


def test_build_cost_section_of_rendered_empty_table():
    section = build_cost_section(render_cost_table([]), 80)

    assert section == ["Cost Attribution:", "  No fills today"]


def test_build_cost_section_ignores_width_value():
    data = [CostPanelData("s1", "TMFA6", 2, 30000, 10000)]
    rendered = render_cost_table(data)

    assert build_cost_section(rendered, 40) == build_cost_section(rendered, 400)
