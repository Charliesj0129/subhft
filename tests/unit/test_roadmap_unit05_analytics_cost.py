"""Fill reporting must count tax only once in the all-in fee."""

import sqlite3

from hft_platform.analytics.queries import query_daily_pnl


def test_daily_cost_counts_all_in_fee_once_with_tax():
    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS hft")
    connection.execute(
        "CREATE TABLE hft.fills (strategy_id TEXT, symbol TEXT, qty INTEGER, "
        "fee_scaled INTEGER, tax_scaled INTEGER, ts_exchange INTEGER)"
    )
    connection.execute("INSERT INTO hft.fills VALUES ('s', 'SYM', 1, 20000, 10000, 1)")
    connection.create_function("toDate", 1, lambda _ts: "2026-01-01")

    class Client:
        def execute(self, sql, parameters):
            return connection.execute(sql.replace("%(date)s", ":date"), parameters).fetchall()

    result = query_daily_pnl(Client(), "2026-01-01")
    assert result[0]["total_cost_ntd"] == 2
