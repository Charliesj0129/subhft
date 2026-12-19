"""Coverage tests for notifications/templates.py reload, truncation and stuck-position renders."""

from __future__ import annotations

import pytest

from hft_platform.notifications import templates


def test_render_symbol_reload_failed_lists_reason_count_and_limit():
    text = templates.render_symbol_reload_failed(reason="exceeds_limit", count=1500, limit=1000)

    lines = text.splitlines()
    assert lines[:4] == [
        "🔴 Symbol reload FAIL",
        "reason: exceeds_limit",
        "count: 1500",
        "limit: 1000",
    ]
    assert "config/symbols.yaml" in lines[4]
    assert "HFT_MAX_SUBSCRIPTIONS" in lines[4]


@pytest.mark.parametrize(
    ("requested", "subscribed", "dropped"),
    [(300, 200, 100), (200, 200, 0), (150, 200, 0)],
    ids=["shortfall", "exact", "oversubscribed_clamped_to_zero"],
)
def test_render_subscription_truncated_reports_dropped_symbols(requested, subscribed, dropped):
    text = templates.render_subscription_truncated("conn_limit", requested, subscribed, 200)

    lines = text.splitlines()
    assert lines[0] == "⚠️ Quote subscription TRUNCATED"
    assert lines[1] == "reason: conn_limit"
    assert f"shard_size: {requested}" in lines
    assert f"subscribed_this_facade: {subscribed}" in lines
    assert f"dropped_this_facade: {dropped}" in lines
    assert "per_conn_limit: 200" in lines


def test_render_subscription_truncated_includes_conn_line_only_when_conn_id_given():
    with_conn = templates.render_subscription_truncated("conn_limit", 300, 200, 200, conn_id="3")
    without_conn = templates.render_subscription_truncated("conn_limit", 300, 200, 200)

    assert with_conn.splitlines()[2] == "conn: 3"
    assert "conn:" not in without_conn
    assert without_conn.splitlines()[2] == "shard_size: 300"
    assert "do NOT blindly raise HFT_QUOTE_CONNECTIONS" in with_conn


def test_render_subscription_truncated_renders_conn_id_zero():
    text = templates.render_subscription_truncated("conn_limit", 300, 200, 200, conn_id="0")

    assert "conn: 0\n" in text


@pytest.mark.parametrize(
    ("net_qty", "side", "qty"),
    [(3, "LONG", 3), (-2, "SHORT", 2)],
    ids=["long", "short"],
)
def test_render_position_stuck_shows_side_quantity_and_duration(net_qty, side, qty):
    text = templates.render_position_stuck(strategy_id="r47", symbol="TMFL6", net_qty=net_qty, age_s=605)

    assert text.splitlines() == [
        "⚠️ 部位卡住",
        "策略: r47",
        f"合約: TMFL6  方向: {side}  口數: {qty}",
        "持有時間: 10 分 5 秒 (無新成交)",
        "請檢查策略是否 deadlock。",
    ]


@pytest.mark.parametrize(
    ("unrealized", "expected"),
    [(1500, "未實現損益: +1500 NTD"), (-2500, "未實現損益: -2500 NTD"), (0, "未實現損益: +0 NTD")],
)
def test_render_position_stuck_adds_signed_unrealized_pnl_line(unrealized, expected):
    text = templates.render_position_stuck(
        strategy_id="r47", symbol="TMFL6", net_qty=1, age_s=60, unrealized_ntd=unrealized
    )

    lines = text.splitlines()
    assert lines[3] == "持有時間: 1 分 0 秒 (無新成交)"
    assert lines[4] == expected
    assert lines[5] == "請檢查策略是否 deadlock。"


def test_render_position_stuck_escapes_html_in_identifiers():
    text = templates.render_position_stuck(strategy_id="<b>x</b>", symbol="A&B", net_qty=1, age_s=1)

    assert "策略: &lt;b&gt;x&lt;/b&gt;" in text
    assert "合約: A&amp;B" in text
    assert "<b>" not in text
