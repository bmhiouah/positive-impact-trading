"""Causal calendar studies, using stored-style OHLCV and a deterministic signal fixture."""

from dataclasses import replace
from datetime import date, timedelta
from itertools import groupby
from math import prod

import numpy as np
import pytest

from marketmind import contest, momentum
from marketmind.backtest.daily import DailyPortfolio, SignalSeries
from marketmind.backtest.walk_forward import (
    CAPITAL, METHODS, Candidate, Method, Performance, StudyUnavailable, _choose,
    run_walk_forward,
)
from marketmind.fees.ibkr_us_equity import buy_fees, sell_fees
from marketmind.stock_specs.loader import StockSpec

SPEC = StockSpec("AAA", entry="dip", fixed_take_profit_pct=0.05, fixed_stop_pct=0.03)
ENTRIES = ("dip", "breakout")
AS_OF = date(2025, 1, 17)


def _book():
    days = []
    day = date(2020, 1, 1)
    while day < AS_OF:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    n = len(days)
    return dict(dates=days, open=np.full(n, 100.), high=np.full(n, 101.), low=np.full(n, 99.),
                close=np.full(n, 100.), volume=np.full(n, 500.))


def _series(spec, signal):
    return SignalSeries(spec, contest.rule_from_spec(spec), np.array(signal, dtype=bool),
                        np.ones(len(signal), dtype=bool), np.ones(len(signal)))


@pytest.fixture
def calendar_book(monkeypatch):
    # Dip signals at the end of each month and breakout after its first close.
    # Dip wins in odd months and breakout wins in even months. The next month
    # always reverses the edge, making any reuse of training returns obvious.
    book = _book()
    signals = {e: np.zeros(len(book["dates"]), dtype=bool) for e in ENTRIES}
    for label, rows in groupby(range(len(book["dates"])), key=lambda i: book["dates"][i][:7]):
        first, second, *_ = list(rows)
        if first:
            signals["dip"][first - 1] = True
        signals["breakout"][first] = True
        win, loss = (first, second) if int(label[5:]) % 2 else (second, first)
        book["high"][win] = 106
        book["low"][loss] = 96

    def prepare(data, spec, atr):
        return _series(spec, signals[spec.entry][:len(data["dates"])])

    monkeypatch.setattr(SignalSeries, "prepare", staticmethod(prepare))
    return book


def _run(book, **kwargs):
    return run_walk_forward(book, kwargs.pop("spec", SPEC), entries=ENTRIES,
                            as_of=kwargs.pop("as_of", AS_OF), **kwargs)


def _track(report, method=Method()):
    return next(r for r in report.methods if r.method == method)


def test_january_winner_used_in_february_once_and_only_after_month_end(calendar_book):
    report = _run(calendar_book)
    monthly = _track(report)
    w = next(w for w in monthly.windows if w.start == "2023-02-01")
    assert w.choice.training_start == "2023-01-02"
    assert w.choice.decision_day == "2023-01-31"
    assert w.choice.pick == "dip" and w.choice.score > 0
    assert w.end == "2023-02-28"
    assert w.performance.net < 0
    assert w.performance.entries == w.performance.exits == 1
    qty = momentum.share_quantity(w.start_value, 100, 97, cash=w.start_value)
    fees = buy_fees(qty, 100) + sell_fees(qty, 97)
    assert w.performance.fees == pytest.approx(fees)
    assert w.end_value == pytest.approx(w.start_value - qty * 3 - fees)
    assert next(x for x in monthly.windows if x.start == "2023-03-01").choice.pick == "breakout"
    assert monthly.values[0] == CAPITAL
    assert monthly.values[-1] == pytest.approx(CAPITAL * prod(1 + x.performance.net for x in monthly.windows))
    assert all(a.end_value == b.start_value for a, b in zip(monthly.windows, monthly.windows[1:]))


def test_independent_windows_common_boundaries_and_continuing_account(calendar_book):
    report = _run(calendar_book)
    assert len(report.methods) == len(METHODS) == 18
    dates = report.baseline.month_ends
    assert all(t.month_ends == dates for t in report.methods)
    assert len(report.validation.month_ends) == 12
    assert report.validation.start == "2024-01-01" and report.validation.end == "2024-12-31"
    assert report.validation.values[0] == report.leader.values[-1]
    assert report.validation_baseline.values[0] == report.baseline.values[-1]
    assert report.validation.method == report.leader.method
    q = _track(report, Method(1, 3)).windows[0]
    s = _track(report, Method(6, 1)).windows[0]
    assert q.choice.decision_day == s.choice.decision_day
    assert q.choice.training_start == "2020-07-01" and q.end == "2020-10-30"
    assert s.choice.training_start == "2020-02-03" and s.end == "2020-08-31"
    assert report.current.decision_day <= "2024-12-31"
    assert report.next_review > "2024-12"


def test_holdout_prices_cannot_change_method_or_development(calendar_book):
    before = _run(calendar_book)
    i = calendar_book["dates"].index("2024-01-01")
    calendar_book["high"][i:] = 106
    calendar_book["low"][i:] = 99
    after = _run(calendar_book)
    assert before.methods == after.methods and before.baseline == after.baseline
    assert before.validation.method == after.validation.method
    assert before.validation.performance != after.validation.performance


def test_prefix_and_current_partial_month_do_not_change_prior_decisions(calendar_book):
    shorter = _run(calendar_book, as_of=date(2024, 1, 10))
    full = _run(calendar_book)
    for method in METHODS:
        old = _track(shorter, method)
        new = _track(full, method)
        assert old.values == new.values[:len(old.values)]
        assert [w.choice for w in old.windows] == [w.choice for w in new.windows[:len(old.windows)]]
    # Even invalid data from a still-open month cannot leak into this study.
    calendar_book["close"][-1] = np.nan
    assert _run(calendar_book) == full


def test_switch_preserves_original_bracket_and_charges_only_actual_fills():
    book = _book()
    first = _series(SPEC, [True, False, False, False])
    other = _series(replace(SPEC, entry="breakout", fixed_take_profit_pct=0.01),
                    [True, True, True, True])
    book["high"][2] = 102
    book["high"][3] = 106
    account = DailyPortfolio(book, CAPITAL)
    account.step(0, first)
    assert account.entries == 0
    account.step(1, first)
    qty = account.holding.shares
    assert account.holding.entry_i == 1
    account.step(2, other)
    assert account.holding.series is first and not account.trades
    assert account.marked_trades(2)[0].fees == pytest.approx(buy_fees(qty, 100))
    assert account.equity == pytest.approx(CAPITAL - account.fees)
    account.step(3, None)
    assert not account.holding and account.entries == len(account.trades) == 1
    assert account.trades[0].exit_price == 105
    assert account.equity == pytest.approx(CAPITAL + qty * 5 - buy_fees(qty, 100) - sell_fees(qty, 105))


def test_nonmarketable_entry_does_not_get_a_synthetic_fill():
    book = _book()
    book["open"][1] = 101
    account = DailyPortfolio(book, CAPITAL)
    account.step(1, _series(SPEC, [True, True]))
    assert account.equity == CAPITAL and not account.entries and not account.fees


def test_costs_are_currency_specific(calendar_book):
    eur = replace(SPEC, currency="EUR")
    with pytest.raises(StudyUnavailable, match="fee per fill in EUR"):
        _run(calendar_book, spec=eur)
    report = _run(calendar_book, spec=eur, local_fee=2.5)
    assert _track(report).windows[0].performance.fees == 5


def test_ties_inactivity_and_positive_hurdle():
    flat = Candidate("trend", Performance(0, 0, 0, 0, 0))
    higher = Candidate("m12", Performance(0.06, 0.05, 3, 3, 20))
    lower = Candidate("dip", Performance(0.05, 0.01, 2, 2, 10))
    tied = Candidate("breakout", lower.performance)
    loss = Candidate("m3", Performance(-0.01, 0.02, 1, 1, 1))
    pool = [higher, tied, lower, flat]
    assert _choose(Method(), pool, "", "", False).pick == "m12"
    assert _choose(Method(score="Return − drawdown"), pool, "", "", False).pick == "breakout"
    assert _choose(Method(), [loss, flat], "", "", False).pick == "m3"
    assert _choose(Method(), [loss, flat], "", "", True).pick is None
    assert _choose(Method(), [flat], "", "", False).pick is None


def test_missing_and_flat_data_are_not_recommendations():
    book = _book()
    report = _run(book)
    assert not report.leader and not report.current and not report.validation
    assert not any(r.performance.entries or r.performance.net for r in report.methods)
    cutoff = book["dates"].index("2021-02-01")
    short = {k: v[:cutoff] for k, v in book.items()}
    with pytest.raises(StudyUnavailable, match="usable months"):
        _run(short)
    gap = {k: np.delete(v, np.s_[400:420]) for k, v in book.items()}
    with pytest.raises(StudyUnavailable, match="coverage is incomplete"):
        _run(gap)
    with pytest.raises(StudyUnavailable, match="disabled"):
        _run(book, spec=replace(SPEC, enabled=False))
    with pytest.raises(StudyUnavailable, match="at least two"):
        run_walk_forward(book, SPEC, entries=("m3",), as_of=AS_OF)
