"""Calendar walk-forward research for one listing, without any broker or journal access.

Training portfolios start flat and are discarded at each ranking date. Each
selection policy owns a different, continuous forward account. Only the policy
chosen from development results and the fixed file rule enter the final year.
"""

from __future__ import annotations

import calendar
import math
from dataclasses import dataclass
from datetime import date
from itertools import groupby, product

import numpy as np

from marketmind import contest
from marketmind.backtest.daily import DailyPortfolio, SignalSeries
from marketmind.live_specs import variant
from marketmind.stock_specs.loader import StockSpec

CAPITAL = 100_000.0
INTERVALS = (1, 3, 6)
RESERVED_MONTHS = 12
MIN_DEVELOPMENT = 12
SCORES = ("Net return", "Return − drawdown")


class StudyUnavailable(ValueError):
    """A missing input prevents a comparable, chronological study."""


@dataclass(frozen=True)
class Method:
    lookback: int = 1
    review: int = 1
    score: str = SCORES[0]

    @property
    def label(self):
        return f"{self.score} · {self.lookback}m / {self.review}m"


METHODS = tuple(Method(*args) for args in product(INTERVALS, INTERVALS, SCORES))


@dataclass(frozen=True)
class Performance:
    net: float
    drawdown: float  # non-negative loss from the highest equity so far
    entries: int
    exits: int
    fees: float

    @property
    def adjusted(self):
        return self.net - self.drawdown


@dataclass(frozen=True)
class Candidate:
    entry: str
    performance: Performance

    def score(self, method):
        return self.performance.net if method.score == SCORES[0] else self.performance.adjusted


@dataclass(frozen=True)
class Choice:
    training_start: str
    decision_day: str
    candidates: tuple[Candidate, ...]  # best first, then rules with no fills
    pick: str | None
    score: float | None
    reason: str


@dataclass(frozen=True)
class Window:
    choice: Choice
    start: str
    end: str
    carried: str | None
    start_value: float
    end_value: float
    performance: Performance
    continued: bool


@dataclass(frozen=True)
class Result:
    method: Method | None  # None is the fixed file rule
    start: str
    end: str
    performance: Performance
    windows: tuple[Window, ...]
    month_ends: tuple[str, ...]
    values: tuple[float, ...]  # prior close, then one mark per month
    open_rule: str | None

    @property
    def positive_months(self):
        return sum(b > a for a, b in zip(self.values, self.values[1:]))

    @property
    def decisions(self):
        return sum(not w.continued for w in self.windows)


@dataclass(frozen=True)
class Study:
    methods: tuple[Result, ...]
    baseline: Result
    validation: Result | None
    validation_baseline: Result
    current: Choice | None
    next_review: str | None
    stale: bool

    @property
    def leader(self):
        return self.methods[0] if self.validation else None


@dataclass(frozen=True)
class _Month:
    start: int
    end: int  # inclusive


def _serial(day: date):
    return day.year * 12 + day.month - 1


def _month_label(number: int):
    year, offset = divmod(number, 12)
    return f"{year:04}-{offset + 1:02}"


def _calendar(book, as_of):
    if not book:
        raise StudyUnavailable("No local daily bars. Check Coverage and sync.")
    try:
        dates = [date.fromisoformat(str(d)[:10]) for d in book["dates"]]
    except ValueError as exc:
        raise StudyUnavailable("Invalid dates in the daily history.") from exc
    if any(a >= b for a, b in zip(dates, dates[1:])):
        raise StudyUnavailable("Daily bars must be unique and in chronological order.")
    # Exclude the entire current New York month, including any incomplete day.
    dates = [d for d in dates if d < as_of.replace(day=1)]
    n = len(dates)
    if n < 2:
        raise StudyUnavailable("No completed calendar month in the local history.")
    data = {k: np.asarray(book[k][:n], dtype=float) for k in ("open", "high", "low", "close", "volume")}
    data["dates"] = [d.isoformat() for d in dates]
    for field in ("open", "high", "low", "close", "volume"):
        values = data[field]
        if len(values) != n or not np.all(np.isfinite(values) & (values > 0)):
            raise StudyUnavailable(f"Invalid or missing {field} in the daily history.")
    if (np.any(data["low"] > np.minimum(data["close"], data["open"]))
            or np.any(data["high"] < np.maximum(data["close"], data["open"]))):
        raise StudyUnavailable("Inconsistent daily high or low. Check stored prices.")
    months = []
    for key, rows in groupby(range(n), key=lambda i: _serial(dates[i])):
        indices = list(rows)
        a, b = indices[0], indices[-1]
        # Skip only a truncated opening month. Refuse gaps inside warm-up,
        # development or validation instead of promising a fictitious next open.
        if a == 0 and dates[a].day > 7:
            continue
        if (len(indices) < 15 or dates[a].day > 7
                or calendar.monthrange(dates[b].year, dates[b].month)[1] - dates[b].day > 6
                or any((dates[i] - dates[i-1]).days > 7 for i in indices if i)):
            raise StudyUnavailable(f"Daily coverage is incomplete around {_month_label(key)}. "
                                   "Fill gaps before comparing methods.")
        months.append(_Month(a, b))
    return data, months, _serial(as_of) - _serial(dates[-1]) > 1


def _performance(values, entries, exits, fees):
    high = values[0]
    drawdown = 0.0
    for value in values:
        high = max(high, value)
        drawdown = max(drawdown, 1 - value / high)
    return Performance(values[-1] / values[0] - 1, drawdown, entries, exits, fees)


def _choose(method, scores, start, end, positive_only):
    # Input order is the stable contest.ENTRIES order regardless of UI order.
    ranked = tuple(sorted(scores, key=lambda c: (
        not c.performance.entries, -c.score(method), c.performance.drawdown)))
    best = ranked[0]
    score = best.score(method)
    if not best.performance.entries:
        return Choice(start, end, ranked, None, None, "No candidate filled in training")
    if positive_only and score <= 0:
        return Choice(start, end, ranked, None, None, "No positive training score")
    reason = "Highest " + method.score.lower()
    if any(c.performance.entries and c.score(method) == score for c in ranked[1:]):
        reason += " · tie resolved by drawdown then rule order"
    return Choice(start, end, ranked, best.entry, score, reason)


def _holding(portfolio):
    return portfolio.holding.series.spec.entry if portfolio.holding else None


class _Experiment:
    def __init__(self, book, spec, entries, as_of, positive_only, local_fee):
        if not spec.enabled:
            raise StudyUnavailable("This stock file is disabled.")
        if spec.currency != "USD" and (local_fee is None or not math.isfinite(local_fee) or local_fee <= 0):
            raise StudyUnavailable(f"Enter an estimated fee per fill in {spec.currency} to compare after costs.")
        self.fee = local_fee or 0.0
        self.spec = spec
        self.entries = tuple(e for e in contest.ENTRIES if e in entries)
        if len(self.entries) < 2 or set(entries) - set(contest.ENTRIES):
            raise StudyUnavailable("Choose at least two supported signals to compare.")
        self.positive_only = positive_only
        self.book, months, self.stale = _calendar(book, as_of)
        self.dates = self.book["dates"]
        atr = contest._atr_array(self.book["high"], self.book["low"], self.book["close"], spec.atr_period)
        self.series = {entry: SignalSeries.prepare(self.book, variant(spec, entry), atr)
                       for entry in dict.fromkeys((*self.entries, spec.entry))}
        # All methods, including the shortest, get exactly the same first date.
        ready = np.logical_and.reduce([s.known for s in self.series.values()]) & (atr > 0)
        first = next((i for i, m in enumerate(months) if m.start and ready[m.start - 1]), len(months))
        self.months = months[first:]
        self.start = max(INTERVALS)
        self.split = len(self.months) - RESERVED_MONTHS
        required = self.start + MIN_DEVELOPMENT + RESERVED_MONTHS
        if len(self.months) < required:
            raise StudyUnavailable(
                f"{len(self.months)} usable months after signal warm-up. Need {required} "
                f"for {self.start} months of ranking, {MIN_DEVELOPMENT} of comparison and "
                f"{RESERVED_MONTHS} of validation. Load more daily history.")
        self.training = {}

    def account(self):
        return DailyPortfolio(self.book, CAPITAL, local_fee=self.fee)

    def choose(self, method, month):
        """Rank at the close immediately preceding month, never after it."""
        key = month, method.lookback
        first = self.months[month - method.lookback].start
        last = self.months[month - 1].end
        if key not in self.training:
            scores = []
            for entry in self.entries:
                shadow = self.account()
                values = [CAPITAL]
                for i in range(first, last + 1):
                    values.append(shadow.step(i, self.series[entry]))
                stats = _performance(values, shadow.entries, len(shadow.trades), shadow.fees)
                scores.append(Candidate(entry, stats))
            self.training[key] = scores
        return _choose(method, self.training[key], self.dates[first], self.dates[last], self.positive_only)

    def evaluate(self, method, account, start, stop):
        """Run disjoint calendar windows on one account. Split only the reporting."""
        first = self.months[start].start
        last = self.months[stop - 1].end
        days = [account.equity]
        marks = [account.equity]
        dates, windows = [], []
        fees, entered, exited = account.fees, account.entries, len(account.trades)
        month = start
        while month < stop:
            if method:
                due = month - (month - self.start) % method.review
                choice = self.choose(method, due)
                selected = self.series.get(choice.pick)
                until = min(stop, due + method.review)
            else:
                selected = self.series[self.spec.entry]
                until = stop
            initial = account.entries, len(account.trades), account.fees
            carried = _holding(account)
            offset = len(days) - 1
            for m in self.months[month:until]:
                for i in range(m.start, m.end + 1):
                    days.append(account.step(i, selected))
                marks.append(account.equity)
                dates.append(self.dates[m.end])
            if method:
                perf = _performance(days[offset:], account.entries - initial[0],
                                    len(account.trades) - initial[1], account.fees - initial[2])
                windows.append(Window(choice, self.dates[self.months[month].start], dates[-1],
                                      carried, days[offset], days[-1], perf, due < month))
            month = until
        stats = _performance(days, account.entries - entered, len(account.trades) - exited, account.fees - fees)
        return Result(method, self.dates[first], self.dates[last], stats, tuple(windows),
                      tuple(dates), tuple(marks), _holding(account))


def _merit(result):
    p = result.performance
    # Prefer repeat observations. With sparse fills, show the strongest
    # observed experiment as exploratory and decline a recommendation in UI.
    return (p.entries >= 3, p.entries > 0, p.adjusted, -p.drawdown, result.positive_months)


def run_walk_forward(book: dict | None, spec: StockSpec, *, as_of: date,
                     entries=contest.ENTRIES, positive_only=False, local_fee=None) -> Study:
    """Freeze a method using development results, then continue only that account.

    No downstream result can change the ranking. The winning policy can learn
    from already completed validation months at each scheduled review.
    """
    lab = _Experiment(book, spec, entries, as_of, positive_only, local_fee)
    accounts = {method: lab.account() for method in METHODS}
    methods = [lab.evaluate(m, accounts[m], lab.start, lab.split) for m in METHODS]
    ranked = tuple(sorted(methods, key=_merit, reverse=True))
    reference = lab.account()
    baseline = lab.evaluate(None, reference, lab.start, lab.split)
    frozen = ranked[0].method if ranked[0].performance.entries else None
    end = len(lab.months)
    benchmark = lab.evaluate(None, reference, lab.split, end)
    if frozen is None:
        return Study(ranked, baseline, None, benchmark, None, None, lab.stale)
    validation = lab.evaluate(frozen, accounts[frozen], lab.split, end)
    latest = end - (end - lab.start) % frozen.review
    current = lab.choose(frozen, latest)
    next_review = _month_label(_serial(date.fromisoformat(current.decision_day)) + frozen.review)
    return Study(ranked, baseline, validation, benchmark, current, next_review, lab.stale)
