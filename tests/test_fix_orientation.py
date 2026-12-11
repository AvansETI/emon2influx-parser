from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from emon2influx.tools.fix_orientation import apply as apply_mod
from emon2influx.tools.fix_orientation.plan import Period, Plan, make_plan
from emon2influx.tools.fix_orientation.store import (
    Correction,
    EnergyPoint,
    day_start,
    local_day,
)
from emon2influx.tools.fix_orientation.votes import DayStats, Vote, segments, vote_days

SIG = "2019-ETI-EMON-V01-A1B2C3-000000"
START = date(2025, 1, 1)


def day(i: int) -> date:
    return START + timedelta(days=i)


def stats(i: int, *, swapped: bool = False, points: int = 2880, use: float = 10.0) -> DayStats:
    export = 1.0
    consumed, produced = (export, use) if swapped else (use, export)
    return DayStats(day(i), points, use, consumed, produced)


class TestVotes:
    def test_votes(self) -> None:
        votes = vote_days(
            [stats(0), stats(1, swapped=True), stats(2, points=100), stats(3, use=0.2)]
        )
        assert [v.vote for v in votes] == [Vote.AS_NAMED, Vote.SWAPPED, Vote.UNCLEAR, Vote.UNCLEAR]

    def test_counters_equally_close_is_unclear(self) -> None:
        [vote] = vote_days([DayStats(day(0), 2880, 5.0, 5.1, 4.95)])
        assert vote.vote is Vote.UNCLEAR

    def test_swapped_run_is_corrected_and_noise_absorbed(self) -> None:
        days = [stats(i) for i in range(5)]
        days += [stats(i, swapped=True) for i in range(5, 20)]
        days[12] = stats(12)  # one odd day inside the swapped run
        days += [stats(i) for i in range(20, 25)]
        result = segments(vote_days(days))
        assert [(s.orientation, s.first, s.last, s.correct) for s in result] == [
            (Vote.AS_NAMED, day(0), day(4), False),
            (Vote.SWAPPED, day(5), day(19), True),
            (Vote.AS_NAMED, day(20), day(24), False),
        ]
        assert result[1].agreement == pytest.approx(14 / 15)

    def test_gaps_are_filled_only_between_agreeing_neighbours(self) -> None:
        days = [stats(i, swapped=True) for i in range(5)]
        days += [stats(i, points=10) for i in range(5, 8)]  # unclear gap
        days += [stats(i, swapped=True) for i in range(8, 12)]
        days += [stats(i, points=10) for i in range(12, 14)]
        days += [stats(i) for i in range(14, 20)]
        result = segments(vote_days(days))
        assert (result[0].orientation, result[0].first, result[0].last) == (
            Vote.SWAPPED,
            day(0),
            day(11),
        )
        assert result[1].orientation is Vote.UNCLEAR  # swapped → as-named inside a gap
        assert (result[1].first, result[1].last) == (day(12), day(13))

    def test_short_swapped_run_is_only_reported(self) -> None:
        days = [stats(i) for i in range(5)] + [stats(5, swapped=True), stats(6, swapped=True)]
        result = segments(vote_days(days))
        assert result[-1].orientation is Vote.SWAPPED and not result[-1].correct


class FakeStore:
    """Hourly points per day; counters swapped on the days given."""

    bucket = "test"
    measurement = "dsmr"

    def __init__(self, days: int, swapped_days: set[int]) -> None:
        self.points: dict[int, tuple[float, float]] = {}
        self.records: list[Correction] = []
        self.writes = 0
        consumed = produced = 1000.0
        for i in range(days):
            start = day_start(day(i))
            for h in range(24):
                consumed += 10 / 24
                produced += 1 / 24
                ns = int((start + timedelta(hours=h)).timestamp()) * 1_000_000_000
                self.points[ns] = (
                    (produced, consumed) if i in swapped_days else (consumed, produced)
                )

    def signatures(self, start: datetime, stop: datetime) -> list[str]:
        return [SIG]

    def _in(self, start: datetime, stop: datetime) -> list[int]:
        lo, hi = start.timestamp() * 1e9, stop.timestamp() * 1e9
        return sorted(ns for ns in self.points if lo <= ns < hi)

    def daily_stats(self, signature: str, start: datetime, stop: datetime) -> list[DayStats]:
        by_day: dict[date, list[int]] = {}
        for ns in self._in(start, stop):
            by_day.setdefault(local_day(datetime.fromtimestamp(ns / 1e9, UTC)), []).append(ns)
        result = []
        for d, stamps in sorted(by_day.items()):
            c = [self.points[ns][0] for ns in stamps]
            p = [self.points[ns][1] for ns in stamps]
            result.append(DayStats(d, len(stamps), 10 * 23 / 24, max(c) - min(c), max(p) - min(p)))
        return result

    def energy_points(
        self, signature: str, start: datetime, stop: datetime
    ) -> Iterator[EnergyPoint]:
        for ns in self._in(start, stop):
            yield EnergyPoint(ns, *self.points[ns])

    def raw_lines(
        self, signature: str, start: datetime, stop: datetime, fields: tuple[str, ...]
    ) -> Iterator[str]:
        return iter(())

    def corrections(self, signature: str) -> list[Correction]:
        return list(self.records)

    def write(self, lines: list[str]) -> None:
        self.writes += 1
        for line in lines:
            head, fields, stamp = line.split(" ")
            values = dict(f.split("=", 1) for f in fields.split(","))
            if head.startswith("dsmr_corrections"):
                self.records.append(
                    Correction(
                        SIG,
                        datetime.fromisoformat(values["from"].strip('"')),
                        datetime.fromisoformat(values["to"].strip('"')),
                        values["kind"].strip('"'),
                        datetime.fromtimestamp(int(stamp) / 1e9, UTC),
                    )
                )
            else:
                self.points[int(stamp)] = (
                    float(values["energy_consumed"]),
                    float(values["energy_produced"]),
                )


UNTIL = day_start(day(30))


def plan_for(store: FakeStore) -> Plan:
    return make_plan(store, [SIG], day_start(day(0)), UNTIL)


def test_plan_finds_the_swapped_period_with_dutch_day_bounds() -> None:
    plan = plan_for(FakeStore(40, set(range(10, 25))))
    [period] = plan.periods()
    assert (period.first_day, period.last_day) == ("2025-01-11", "2025-01-25")
    start, stop = period.bounds()
    assert start == datetime(2025, 1, 10, 23, tzinfo=UTC)  # 00:00 Dutch winter time
    assert stop == datetime(2025, 1, 25, 23, tzinfo=UTC)


def test_period_is_clipped_at_the_switch() -> None:
    plan = plan_for(FakeStore(40, set(range(20, 40))))
    [period] = plan.periods()
    assert period.bounds()[1] == UNTIL


def test_apply_swaps_once_records_and_verifies(tmp_path: Path) -> None:
    store = FakeStore(40, set(range(10, 25)))
    before = dict(store.points)
    [period] = plan_for(store).periods()
    result = apply_mod.apply_period(store, period, tmp_path, "dsmr")
    assert result.points == 15 * 24
    assert result.verified[Vote.AS_NAMED.value] == 15
    start, stop = period.bounds()
    for ns in store._in(start, stop):
        assert store.points[ns] == (before[ns][1], before[ns][0])
    assert [c.kind for c in store.records] == ["counters_swapped"]
    assert plan_for(store).periods() == []  # nothing left to correct


def test_running_again_after_an_interruption_does_not_swap_back(tmp_path: Path) -> None:
    store = FakeStore(40, set(range(10, 25)))
    [period] = plan_for(store).periods()
    apply_mod.apply_period(store, period, tmp_path, "dsmr")
    after = dict(store.points)
    # As if the record was never written: the same period is applied again from the backup.
    apply_mod.apply_period(store, period, tmp_path, "dsmr")
    assert store.points == after


def test_restore_brings_back_the_original_and_cancels_the_record(tmp_path: Path) -> None:
    store = FakeStore(40, set(range(10, 25)))
    before = dict(store.points)
    [period] = plan_for(store).periods()
    result = apply_mod.apply_period(store, period, tmp_path, "dsmr")
    restored, points = apply_mod.restore(store, result.backup)
    assert points == 15 * 24 and restored.signature == SIG
    assert store.points == before
    assert not apply_mod.already_corrected(store, period)
    assert len(plan_for(store).periods()) == 1


def test_swapped_line() -> None:
    line = f"dsmr,signature={SIG} energy_consumed=1.5,energy_produced=2.25 123"
    assert apply_mod.swapped(line) == (
        f"dsmr,signature={SIG} energy_consumed=2.25,energy_produced=1.5 123"
    )


def test_retry_then_resume_message() -> None:
    class Failing(FakeStore):
        def write(self, lines: list[str]) -> None:
            raise ConnectionError("down")

    store = Failing(1, set())
    with pytest.raises(RuntimeError, match="run again to resume"):
        apply_mod.write_lines(store, iter(["x"]), sleep=lambda s: None)


def test_cli_refuses_production_without_flag(tmp_path: Path) -> None:
    from emon2influx.tools.fix_orientation.__main__ import main

    env = tmp_path / "env"
    env.write_text(
        "INFLUX_URL=http://127.0.0.1:9\nINFLUX_ORG=o\nINFLUX_BUCKET=p1-smartmeters\n"
        "INFLUX_TOKEN=t\n"
    )
    with pytest.raises(SystemExit, match="--allow-production"):
        main(["restore", "--env", str(env), "--backup", str(tmp_path / "x.lp.gz"), "--yes"])
    with pytest.raises(SystemExit, match="--yes"):
        main(["restore", "--env", str(env), "--backup", str(tmp_path / "x.lp.gz")])


def test_nanoseconds_keeps_the_exact_time():
    from emon2influx.tools.fix_orientation.store import nanoseconds

    # 2024-05-27T22:00:06.51152986Z: the last three digits must survive
    assert nanoseconds({"_ns": 1716847206511529860}) == 1716847206511529860


def test_delete_stop_is_the_last_nanosecond_before_the_day_boundary():
    from datetime import UTC, datetime

    from emon2influx.tools.fix_orientation.store import _before

    assert _before(datetime(2024, 5, 28, 22, 0, tzinfo=UTC)) == "2024-05-28T21:59:59.999999999Z"


def test_rate_limiter_allows_a_burst_then_paces_to_the_rate():
    from emon2influx.tools.fix_orientation.store import RateLimiter

    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(60, burst=3, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        limiter.wait()
    assert slept == []  # the burst goes through at once
    for _ in range(5):
        limiter.wait()
    assert slept == [1.0] * 5  # 60 per minute: one per second


def test_rate_limiter_is_off_at_zero():
    from emon2influx.tools.fix_orientation.store import RateLimiter

    slept: list[float] = []
    limiter = RateLimiter(0, sleep=slept.append)
    for _ in range(100):
        limiter.wait()
    assert slept == []


def test_limited_api_repeats_a_failing_read_and_then_gives_up():
    import pytest

    from emon2influx.tools.fix_orientation.store import RateLimiter, _Limited

    class Api:
        calls = 0

        def query(self, flux: str) -> str:
            self.calls += 1
            if self.calls < 3:
                raise OSError("connection closed")
            return "ok"

    api, slept = Api(), []
    limited = _Limited(api, RateLimiter(0), retries=5, sleep=slept.append)
    assert limited.query("x") == "ok"
    assert slept == [1, 2]

    class Down:
        def query(self, flux: str) -> str:
            raise OSError("down")

    with pytest.raises(OSError):
        _Limited(Down(), RateLimiter(0), retries=2, sleep=lambda s: None).query("x")


def test_edge_state() -> None:
    a = EnergyPoint(1, 5000.0, 1000.0)
    assert apply_mod.edge_state(a, EnergyPoint(2, 5001.0, 1000.5)) == "continuous"
    assert apply_mod.edge_state(a, EnergyPoint(2, 1000.5, 5001.0)) == "flip"
    assert apply_mod.edge_state(a, EnergyPoint(2, 9000.0, 3000.0)) == "step"
    assert apply_mod.edge_state(None, a) == "nodata"
    # Nearly equal counters cannot be told apart.
    assert (
        apply_mod.edge_state(EnergyPoint(1, 5000.0, 4990.0), EnergyPoint(2, 5001.0, 4991.0))
        == "ambiguous"
    )


def test_apply_refuses_a_period_that_would_break_the_counters(tmp_path: Path) -> None:
    # Nothing is really swapped: the counters carry on at both edges.
    store = FakeStore(60, set())
    period = Period(
        SIG,
        day_start(day(30)).isoformat(),
        day_start(day(40)).isoformat(),
        day(30).isoformat(),
        day(39).isoformat(),
        10,
        10,
        1.0,
    )
    before = dict(store.points)
    with pytest.raises(apply_mod.EdgeError):
        apply_mod.apply_period(store, period, tmp_path, "dsmr")
    assert store.points == before and store.records == []
    apply_mod.apply_period(store, period, tmp_path, "dsmr", allow_continuous_edges=True)
    assert store.records


def test_apply_stops_where_the_original_flips_back(tmp_path: Path) -> None:
    store = FakeStore(60, set(range(10, 25)))
    before = dict(store.points)
    # The plan reaches past the real end (day 25 is already as named).
    period = Period(
        SIG,
        day_start(day(10)).isoformat(),
        day_start(day(30)).isoformat(),
        day(10).isoformat(),
        day(29).isoformat(),
        15,
        20,
        1.0,
    )
    result = apply_mod.apply_period(store, period, tmp_path, "dsmr")
    assert result.cut and result.points == 15 * 24
    for ns in store._in(day_start(day(25)), day_start(day(30))):
        assert store.points[ns] == before[ns]  # untouched
    assert set(apply_mod.edges(store, result.period)) <= {"continuous", "ambiguous"}
