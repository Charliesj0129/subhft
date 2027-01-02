"""The bar-study judge on a made-up market whose right answers can be worked out by hand."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research.bar_study import cli, judge
from research.bar_study.data import Market, Store, implied_settlement
from research.bar_study.engine import StrategyError, evaluate, run_strategy

COSTS = {
    "futures_tax_rate": 0.0,
    "futures_slippage_min_pts": 0.5,
    "futures_slippage_rate": 0.0,
    "option_commission_pts": 0.0,
    "option_tax_rate": 0.0,
    "option_slippage_rate": 0.0,
}
FREE = {**COSTS, "futures_slippage_min_pts": 0.0}
TXF_COMMISSION = 0.5  # config/research/cost_profiles.yaml
EXPIRY = pd.Timestamp("2020-01-08")
SPREAD = 40.0  # next month minus front month


def _bars(days: pd.DatetimeIndex, rng: np.random.Generator, spread: float) -> pd.DataFrame:
    frames = []
    level = 10_000.0
    for day in days:
        t = pd.date_range(day + pd.Timedelta(hours=8, minutes=45), periods=300, freq="min")
        path = level + np.cumsum(rng.normal(0, 2, 300)).round()
        opens = np.r_[level, path[:-1]]
        frames.append(pd.DataFrame({"t": t, "open": opens, "close": path, "volume": 10, "day": day}))
        level = path[-1]
    out = pd.concat(frames, ignore_index=True)
    out[["open", "close"]] += spread
    out["high"], out["low"] = out[["open", "close"]].max(axis=1), out[["open", "close"]].min(axis=1)
    return out


@pytest.fixture
def store(tmp_path: Path) -> Store:
    root = tmp_path / "store"
    (root / "options").mkdir(parents=True)
    days = pd.bdate_range("2019-12-02", "2020-02-28")
    index = _bars(days, np.random.default_rng(7), 0.0)
    after = index.day > EXPIRY
    front = index.copy()
    front.loc[after, ["open", "high", "low", "close"]] += SPREAD  # the series now shows the next month
    front = front[~((front.day == EXPIRY) & (front.t >= EXPIRY + pd.Timedelta(hours=13, minutes=30)))]
    second = index.copy()
    second[["open", "high", "low", "close"]] += SPREAD
    for product in ("TXF", "MXF", "TMF"):
        front.to_parquet(root / f"{product}.parquet")
        second.to_parquet(root / f"{product}2!.parquet")
    pd.DataFrame({"series": ["202001"], "expiry": [EXPIRY], "settle": [10_150.0]}).to_parquet(root / "expiries.parquet")
    minutes = pd.date_range(EXPIRY + pd.Timedelta(hours=9), periods=60, freq="min")
    option = pd.DataFrame({"t": minutes, "strike": 10_000, "cp": "C", "volume": 1})
    for column in ("open", "high", "low", "close"):
        option[column] = 200.0
    option.to_parquet(root / "options" / "202001.parquet")
    pd.DataFrame({"day": [EXPIRY], "series": ["202001"], "strike": [10_000], "cp": ["C"], "mark": [150.0]}).to_parquet(
        root / "marks.parquet"
    )
    return Store(root)


def _trades(*rows: tuple[str, str, float]) -> pd.DataFrame:
    out = pd.DataFrame(rows, columns=["t", "instrument", "qty"])
    out["t"] = pd.to_datetime(out.t).astype("datetime64[ns]")
    return out


def _points(result, store: Store, column: str, point_value: int) -> float:
    """Undo the scaling by the contract value of the day before."""
    txf = store.futures("TXF").groupby("day").close.last().reindex(result.daily.index).to_numpy() * 200
    return float((result.daily[column].to_numpy() * np.r_[txf[0], txf[:-1]]).sum() / point_value)


LAST = pd.Timestamp("2020-02-28")


def test_future_fills_at_the_next_open_and_pays_both_sides(store: Store) -> None:
    trades = _trades(("2019-12-10 09:00", "TXF", 1), ("2019-12-12 10:00", "TXF", -1))
    result = evaluate(store, trades, LAST, COSTS)
    bars = store.futures("TXF").set_index("t").open
    move = bars["2019-12-12 10:00"] - bars["2019-12-10 09:00"]
    assert _points(result, store, "gross", 200) == pytest.approx(move)
    assert _points(result, store, "cost", 200) == pytest.approx(2 * (0.5 + TXF_COMMISSION))


def test_a_roll_does_not_book_the_calendar_spread_as_profit(store: Store) -> None:
    trades = _trades(("2020-01-07 09:00", "TXF", 1), ("2020-01-10 09:00", "TXF", -1))
    result = evaluate(store, trades, LAST, COSTS)
    bars = store.futures("TXF").set_index("t").open
    shown = bars["2020-01-10 09:00"] - bars["2020-01-07 09:00"]
    assert _points(result, store, "gross", 200) == pytest.approx(shown - SPREAD)
    assert _points(result, store, "cost", 200) == pytest.approx(4 * (0.5 + TXF_COMMISSION))


def test_an_option_settles_at_the_settlement_price_not_at_the_future(store: Store) -> None:
    result = evaluate(store, _trades(("2020-01-08 09:30", "TXO:202001:C:10000", -1)), LAST, COSTS)
    assert _points(result, store, "gross", 50) == pytest.approx(200 - 150)
    assert _points(result, store, "cost", 50) == pytest.approx(1.0)  # one tick at 200


def test_an_order_after_the_last_bar_is_reported_as_never_filled(store: Store) -> None:
    result = evaluate(store, _trades(("2020-01-08 11:00", "TXO:202001:C:10000", -1)), LAST, COSTS)
    assert result.unfilled == 1
    assert _points(result, store, "gross", 50) == 0.0


def test_settlement_comes_from_quotes_that_agree() -> None:
    quotes = pd.DataFrame(
        {
            "strike": [9_900, 10_000, 10_300, 10_400, 10_100],
            "cp": ["C", "C", "P", "P", "C"],
            "bid": [249.5, 149.5, 149.5, 249.5, 0.0],
            "ask": [250.5, 150.5, 150.5, 250.5, 90.0],
        }
    )
    assert implied_settlement(quotes) == pytest.approx(10_150.0)
    quotes.loc[0, ["bid", "ask"]] += 60
    assert np.isnan(implied_settlement(quotes))


HONEST = """
import pandas as pd
def trades(m):
    f = m.futures("TXF")
    f = f[f.day > f.day.min()]
    first = f.groupby("day").t.first() + pd.Timedelta(minutes={wait})
    enter = pd.DataFrame({{"t": first.values, "instrument": "TXF", "qty": 1}})
    leave = enter.assign(t=enter.t + pd.Timedelta(minutes=30), qty=-1)
    return pd.concat([enter, leave])
"""
PEEKING = """
import numpy as np, pandas as pd
def trades(m):
    f = m.futures("TXF")
    g = f.groupby("day")
    side = np.sign(g.close.last() - g.open.first())
    out = pd.DataFrame({"t": g.t.first().values, "instrument": "TXF", "qty": side.values})
    return pd.concat([out, out.assign(t=out.t + pd.Timedelta(minutes=290), qty=-out.qty)])
"""


@pytest.fixture
def lab(store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Store, judge.Ledger, Path]:
    rules = judge.load_rules()
    rules["windows"] = {"discovery": ["2019-12-02", "2020-01-31"], "heldout": ["2020-02-03", "2020-02-28"]}
    rules["costs"] = FREE
    rules["discovery_gate"] |= {"sharpe_min": -99, "sharpe_cost_x1_5_min": -99, "active_days_min": 1}
    rules["distinct_studies_to_close"] = 1
    monkeypatch.setattr(judge, "load_rules", lambda: rules)
    monkeypatch.setattr(judge, "load_mechanisms", lambda: {"idea": {"state": "open", "idea": "someone is late"}})
    monkeypatch.setattr(judge, "judge_changes", lambda: [])
    monkeypatch.setattr(judge.evidence, "record_exploratory_holdout_access", lambda **_: {})
    return store, judge.Ledger(tmp_path / "evidence"), tmp_path


def _write(folder: Path, text: str, name: str = "s.py") -> Path:
    (folder / name).write_text(text)
    return folder / name


def test_a_strategy_that_uses_the_close_of_the_day_is_refused(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    with pytest.raises(StrategyError, match="look-ahead"):
        judge.study(_write(folder, PEEKING), "idea", store, ledger)
    assert ledger.rows() == []


def test_a_strategy_never_sees_heldout_bars(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    guard = "    assert f.day.max() <= pd.Timestamp('2020-01-31')\n    return pd.concat"
    code = HONEST.format(wait=5).replace("    return pd.concat", guard)
    judge.study(_write(folder, code), "idea", store, ledger)
    assert ledger.rows()[0]["event"] == "study"


def test_heldout_is_read_once_and_a_near_copy_is_refused(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    first = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]
    copy = judge.study(_write(folder, HONEST.format(wait=6)), "idea", store, ledger)["study"]
    before = judge.reads_left(judge.load_rules(), ledger.rows())
    verdict = judge.open_heldout(first, store, ledger)
    assert verdict["passed"] is False
    assert "measured" not in verdict  # a failure says nothing that the next idea could be fitted to
    assert judge.reads_left(judge.load_rules(), ledger.rows()) == before - 1
    for name in (first, copy):
        with pytest.raises(judge.Refused, match="near copy"):
            judge.open_heldout(name, store, ledger)


CLEARS_HELDOUT = {
    "sharpe": 2.0831,
    "sharpe_cost_x1_5": 1.4386,
    "sharpe_double_cost": 0.7942,
    "sharpe_first_half": 2.0,
    "sharpe_second_half": 2.0,
    "sharpe_without_best_5_days": 1.0,
    "active_days": 417.0,
    "p_value": 0.000013,
}


@pytest.mark.parametrize(
    ("measured", "reason", "sentence"),
    [
        ({"p_value": 0.0123}, "too_weak", "only new data can decide"),
        (
            {"p_value": 0.0123, "sharpe_cost_x1_5": -0.4321, "active_days": 3.0},
            "too_weak",
            "within what luck gives",
        ),
        ({"sharpe_cost_x1_5": -0.4321}, "cost", "does not survive costs half as large again"),
        ({"active_days": 3.0}, "too_few_days", "too few held-out days to judge"),
    ],
)
def test_a_failed_read_names_its_kind_and_shows_no_number(
    lab: tuple[Store, judge.Ledger, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    measured: dict[str, float],
    reason: str,
    sentence: str,
) -> None:
    store, ledger, folder = lab
    name = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]
    monkeypatch.setattr(judge, "measure", lambda *_: CLEARS_HELDOUT | measured)
    monkeypatch.setattr(judge, "Ledger", lambda: ledger)
    monkeypatch.setattr(cli, "Store", lambda: store)
    assert cli.main(["open", name]) == 0
    row = ledger.rows()[-1]
    del row["previous"]
    assert row == {"event": "verdict", "study": name, "mechanism": "idea", "passed": False, "reason": reason}
    out = capsys.readouterr().out
    assert f"HELD-OUT FAIL ({reason})" in out and sentence in out
    assert not any(c.isdigit() for c in out.replace(name, ""))


@pytest.mark.parametrize(("measured", "strong"), [({}, True), ({"sharpe": 1.4321}, False), ({"p_value": 0.005}, False)])
def test_a_heldout_pass_is_called_strong_only_by_the_old_numbers(
    lab: tuple[Store, judge.Ledger, Path], monkeypatch: pytest.MonkeyPatch, measured: dict[str, float], strong: bool
) -> None:
    store, ledger, folder = lab
    name = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]
    monkeypatch.setattr(judge, "measure", lambda *_: CLEARS_HELDOUT | measured)
    verdict = judge.open_heldout(name, store, ledger)
    assert verdict["passed"] is True and verdict["strong"] is strong
    assert judge.status(ledger)["strong"] == ([name] if strong else [])
    assert "reason" not in verdict and "reason" not in ledger.rows()[-1]


def test_heldout_stays_shut_for_a_failed_study_and_for_a_changed_judge(
    lab: tuple[Store, judge.Ledger, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, folder = lab
    good = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]
    judge.load_rules()["discovery_gate"]["sharpe_min"] = 99
    bad = judge.study(_write(folder, HONEST.format(wait=60)), "idea", store, ledger)["study"]
    with pytest.raises(judge.Refused, match="did not pass the discovery gate"):
        judge.open_heldout(bad, store, ledger)
    monkeypatch.setattr(judge, "judge_changes", lambda: ["config/research/bar_study/rules.yaml"])
    with pytest.raises(judge.Refused, match="differs from origin/main"):
        judge.open_heldout(good, store, ledger)
    assert not [r for r in ledger.rows() if r["event"] == "open"]


def test_a_study_counts_only_for_the_judge_that_measured_it(
    lab: tuple[Store, judge.Ledger, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, folder = lab
    strategy = _write(folder, HONEST.format(wait=5))
    monkeypatch.setattr(judge, "judge_digest", lambda: "relaxed gate")
    name = judge.study(strategy, "idea", store, ledger)["study"]
    monkeypatch.setattr(judge, "judge_digest", lambda: "checked in")
    with pytest.raises(judge.Refused, match="by this version of the judge"):
        judge.open_heldout(name, store, ledger)
    state = judge.status(ledger)
    assert (state["studies"], state["stale_studies"], state["done"]) == (0, 1, False)
    judge.study(strategy, "idea", store, ledger)
    assert judge.open_heldout(name, store, ledger)["event"] == "verdict"


def test_the_digest_follows_the_judge_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(judge, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(judge, "repo_path", lambda p: tmp_path / p)
    monkeypatch.setattr(judge, "JUDGE_PATHS", ("judge", "rules.yaml"))
    (tmp_path / "judge").mkdir()
    code, rules = _write(tmp_path / "judge", "a"), _write(tmp_path, "b", "rules.yaml")
    seen = {judge.judge_digest()}
    code.write_text("c")
    seen.add(judge.judge_digest())
    rules.write_text("d")
    seen.add(judge.judge_digest())
    assert len(seen) == 3


@pytest.mark.parametrize("damage", ["edited", "missing"])
def test_a_damaged_strategy_file_costs_no_read(lab: tuple[Store, judge.Ledger, Path], damage: str) -> None:
    store, ledger, folder = lab
    code = HONEST.format(wait=5)
    name = judge.study(_write(folder, code), "idea", store, ledger)["study"]
    saved = ledger.root / "studies" / name / "strategy.py"
    if damage == "edited":
        saved.write_text(code + "x = 1")
    else:
        saved.unlink()
    with pytest.raises(judge.Refused, match="missing or was changed"):
        judge.open_heldout(name, store, ledger)
    assert not [r for r in ledger.rows() if r["event"] == "open"]
    saved.write_text(code)
    assert judge.open_heldout(name, store, ledger)["event"] == "verdict"


def test_finished_is_computed_from_the_ledger(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    assert judge.status(ledger)["done"] is False  # nothing tried
    name = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]
    state = judge.status(ledger)
    assert state["done"] is False and state["todo"][0].startswith(f"open {name}")  # passed, not read yet
    judge.open_heldout(name, store, ledger)
    assert judge.status(ledger)["done"] is True


def test_an_edited_ledger_is_refused(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)
    judge.study(_write(folder, HONEST.format(wait=90)), "idea", store, ledger)
    lines = ledger.path.read_text().splitlines()
    ledger.path.write_text("\n".join([lines[0].replace('"failed": []', '"failed": ["x"]'), *lines[1:]]) + "\n")
    with pytest.raises(judge.Refused, match="edited"):
        ledger.rows()


def test_a_closed_mechanism_answers_with_its_evidence(store: Store, tmp_path: Path) -> None:
    with pytest.raises(judge.Refused, match="expiry_pinning is closed"):
        judge.study(_write(tmp_path, HONEST.format(wait=5)), "expiry_pinning", store, judge.Ledger(tmp_path))


def test_program_and_rules_are_consistent() -> None:
    rules, mechanisms = judge.load_rules(), judge.load_mechanisms()
    assert judge.reads_left(rules, []) > 0
    assert judge.window(rules, "discovery")[1] < judge.window(rules, "heldout")[0]
    for key, mechanism in mechanisms.items():
        assert mechanism["state"] in ("open", "closed"), key
        assert mechanism.get("idea" if mechanism["state"] == "open" else "evidence"), key


def test_status_exits_nonzero_while_work_is_left(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HFT_RESEARCH_EVIDENCE_ROOT", str(tmp_path))
    assert cli.main(["status"]) == 1


def test_trades_must_have_the_three_columns(store: Store, tmp_path: Path) -> None:
    path = _write(tmp_path, "import pandas as pd\ndef trades(m):\n    return pd.DataFrame({'t': []})\n")
    with pytest.raises(StrategyError, match="columns"):
        run_strategy(path, Market(store, LAST))


def test_agents_that_write_at_the_same_time_keep_the_ledger_whole(tmp_path: Path) -> None:
    def work(agent: int) -> None:
        for n in range(15):
            judge.Ledger(tmp_path).append(event="study", study=f"{agent}-{n}")

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(8)))
    assert len({r["study"] for r in judge.Ledger(tmp_path).rows()}) == 8 * 15


def test_two_agents_cannot_spend_the_same_heldout_read(lab: tuple[Store, judge.Ledger, Path]) -> None:
    store, ledger, folder = lab
    name = judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)["study"]

    def read(_: int) -> str:
        try:
            return str(judge.open_heldout(name, store, judge.Ledger(folder / "evidence"))["event"])
        except judge.Refused as exc:
            return str(exc)

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(read, range(4)))
    assert answers.count("verdict") == 1
    assert sum("near copy" in a for a in answers) == 3
    assert sum(r["event"] == "open" for r in ledger.rows()) == 1


DAYS = pd.bdate_range("2017-06-01", periods=1375)
PREMISE = {"confidence": 0.95, "worthwhile_sharpe": 0.5}


def _premise(effect: float, cost: float, index: float = 0.0, held: float = 0.0) -> dict[str, float | str]:
    """Days whose gross has exactly this Sharpe by the year, next to an index with a drift of its own."""
    z = np.random.default_rng(3).normal(size=(2, len(DAYS)))
    own, market = (z - z.mean(axis=1, keepdims=True)) / z.std(axis=1, keepdims=True)
    year = judge.YEAR**0.5
    rise = pd.Series(market + index / year, DAYS)
    daily = pd.DataFrame({"gross": own + effect / year + held * rise, "cost": cost / year}, index=DAYS)
    return judge.premise(daily, rise, PREMISE)


@pytest.mark.parametrize(
    ("effect", "cost", "answer"),
    [(2.0, 0.6, "supported"), (1.45, 8.4, "too_small"), (0.0, 4.0, "refuted"), (0.4, 0.1, "cannot_tell")],
)
def test_a_premise_has_four_answers(effect: float, cost: float, answer: str) -> None:
    said = _premise(effect, cost)
    assert said["answer"] == answer and answer in judge.PREMISES
    assert said["effect"] == pytest.approx(effect, abs=0.05)


def test_holding_a_rising_index_supports_no_idea() -> None:
    said = _premise(0.0, 0.06, index=3.0, held=1.0)
    assert said["beta"] == pytest.approx(1.0, abs=0.1)
    assert said["answer"] != "supported"


def test_a_study_says_what_the_days_say_about_its_premise(
    lab: tuple[Store, judge.Ledger, Path], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, folder = lab
    path = _write(folder, HONEST.format(wait=5))
    monkeypatch.setattr(judge, "Ledger", lambda: ledger)
    monkeypatch.setattr(cli, "Store", lambda: store)
    assert cli.main(["study", str(path), "--mechanism", "idea"]) == 0
    assert ledger.rows()[0]["premise"]["answer"] in judge.PREMISES
    assert "PREMISE: " in capsys.readouterr().out


def test_refuted_premises_close_a_mechanism_early(
    lab: tuple[Store, judge.Ledger, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, ledger, folder = lab
    judge.load_rules()["distinct_studies_to_close"] = 99
    judge.load_rules()["refuted_studies_to_close"] = 1
    judge.load_rules()["discovery_gate"]["sharpe_min"] = 99
    monkeypatch.setattr(judge, "premise", lambda *_: {"answer": "cannot_tell"})
    judge.study(_write(folder, HONEST.format(wait=5)), "idea", store, ledger)
    assert judge.status(ledger)["done"] is False
    monkeypatch.setattr(judge, "premise", lambda *_: {"answer": "refuted"})
    judge.study(_write(folder, HONEST.format(wait=60)), "idea", store, ledger)
    assert judge.status(ledger)["done"] is True
