"""Writing step: back up, swap, record and verify (doc/architecture.md §13).

The swapped values are computed from the **backup** (the original values), not from the live
database. Running an interrupted correction again therefore writes the same values once more
and never swaps anything back.
"""

import gzip
import hashlib
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .plan import Period, effective_corrections
from .store import CORRECTIONS, EnergyPoint, Store, checked, energy_line
from .votes import Vote, vote_days

log = logging.getLogger("emon2influx.fix_orientation")

BATCH = 5000
HEADER = "# emon2influx fix_orientation backup"


TOLERANCE_KWH = 50.0
EDGE_DAYS = 3


class EdgeError(RuntimeError):
    """Swapping would break the continuity of the counters at an edge of the period."""


@dataclass
class Result:
    period: Period
    points: int
    backup: Path
    verified: dict[str, int]
    edges: tuple[str, str] = ("", "")
    cut: bool = False  # the original flipped back inside the period; only the part before swapped


def edge_state(before: EnergyPoint | None, after: EnergyPoint | None) -> str:
    """How two neighbouring points relate: the counters carry on, exchange places, or neither.

    A real swap shows as `flip` at an edge of the original data; after a correct correction the
    edge is `continuous`. `continuous` in the original means swapping would create a jump.
    """
    if before is None or after is None:
        return "nodata"
    near = TOLERANCE_KWH
    if (
        abs(after.consumed - before.consumed) < near
        and abs(after.produced - before.produced) < near
    ):
        # With nearly equal counters there is nothing to tell apart.
        return "continuous" if abs(after.consumed - after.produced) > 2 * near else "ambiguous"
    if (
        abs(after.consumed - before.produced) < near
        and abs(after.produced - before.consumed) < near
    ):
        return "flip"
    return "step"


def _first_last(points: Iterator[EnergyPoint]) -> tuple[EnergyPoint | None, EnergyPoint | None]:
    first = last = None
    for point in points:
        first = first or point
        last = point
    return first, last


def edges(store: Store, period: Period) -> tuple[str, str]:
    """Edge states of the data as it is now, around [start, stop)."""
    start, stop = period.bounds()
    window = timedelta(days=EDGE_DAYS)
    _, before = _first_last(store.energy_points(period.signature, start - window, start))
    inside_first, inside_last = _first_last(store.energy_points(period.signature, start, stop))
    after, _ = _first_last(store.energy_points(period.signature, stop, stop + window))
    return edge_state(before, inside_first), edge_state(inside_last, after)


def _point(line: str) -> EnergyPoint:
    _, fields, stamp = line.split(" ")
    values = dict(f.split("=", 1) for f in fields.split(","))
    return EnergyPoint(
        int(stamp), float(values["energy_consumed"]), float(values["energy_produced"])
    )


def flip_back(lines: list[str]) -> int | None:
    """Index of the first point where the original counters exchange places again, if any."""
    previous = None
    for index, line in enumerate(lines):
        point = _point(line)
        if previous is not None and edge_state(previous, point) == "flip":
            return index
        previous = point
    return None


def backup_path(directory: Path, period: Period) -> Path:
    # No signature in the file name; the file itself holds it.
    key = hashlib.sha256(f"{period.signature}|{period.start}|{period.stop}".encode()).hexdigest()
    return directory / f"{period.first_day}_{period.last_day}_{key[:12]}.lp.gz"


def write_backup(store: Store, period: Period, path: Path, measurement: str) -> int:
    """Original values of the period as gzipped line protocol; reused when already complete."""
    if path.exists():
        return sum(1 for line in read_backup(path))
    partial = path.with_suffix(".partial")
    start, stop = period.bounds()
    count = 0
    with gzip.open(partial, "wt", encoding="utf-8") as file:
        file.write(
            f"{HEADER} signature={checked(period.signature)} from={period.start} "
            f"to={period.stop} created={datetime.now(UTC).isoformat()}\n"
        )
        for point in store.energy_points(period.signature, start, stop):
            file.write(energy_line(measurement, period.signature, point) + "\n")
            count += 1
    partial.rename(path)
    return count


def read_backup(path: Path) -> Iterator[str]:
    with gzip.open(path, "rt", encoding="utf-8") as file:
        for line in file:
            if line.strip() and not line.startswith("#"):
                yield line.rstrip("\n")


def swapped(line: str) -> str:
    """The same point with energy_consumed and energy_produced exchanged."""
    head, fields, stamp = line.split(" ")
    values = dict(f.split("=", 1) for f in fields.split(","))
    return (
        f"{head} energy_consumed={values['energy_produced']},"
        f"energy_produced={values['energy_consumed']} {stamp}"
    )


def write_lines(
    store: Store, lines: Iterator[str], *, sleep: Callable[[float], None] = time.sleep
) -> int:
    count = 0
    batch: list[str] = []
    for line in lines:
        batch.append(line)
        if len(batch) >= BATCH:
            _write_with_retry(store, batch, sleep)
            count += len(batch)
            batch = []
    if batch:
        _write_with_retry(store, batch, sleep)
        count += len(batch)
    return count


def _write_with_retry(store: Store, batch: list[str], sleep: Callable[[float], None]) -> None:
    for attempt in range(6):
        try:
            store.write(batch)
            return
        except Exception as error:  # network or server; the run can be repeated safely
            if attempt == 5:
                raise RuntimeError(
                    f"writing failed after retries ({error}); run again to "
                    "resume, the backup makes that safe"
                ) from None
            delay = 2**attempt
            log.warning("write failed (%s); retrying in %d s", error, delay)
            sleep(delay)


def record(store: Store, period: Period, kind: str, points: int) -> None:
    line = (
        f"{CORRECTIONS},signature={checked(period.signature)} "
        f'from="{period.start}",to="{period.stop}",kind="{kind}",points={points}i '
        f"{time.time_ns()}"
    )
    _write_with_retry(store, [line], time.sleep)


def verify(store: Store, period: Period) -> dict[str, int]:
    """Votes per orientation over the period, after the correction."""
    start, stop = period.bounds()
    votes = vote_days(store.daily_stats(period.signature, start, stop))
    counts = {v.value: 0 for v in Vote}
    for vote in votes:
        counts[vote.vote.value] += 1
    return counts


def already_corrected(store: Store, period: Period) -> bool:
    start, stop = period.bounds()
    done = effective_corrections(store.corrections(period.signature))
    return any(c.start < stop and start < c.stop for c in done)


def apply_period(
    store: Store,
    period: Period,
    backups: Path,
    measurement: str,
    *,
    allow_continuous_edges: bool = False,
) -> Result:
    backups.mkdir(parents=True, exist_ok=True)
    path = backup_path(backups, period)
    write_backup(store, period, path, measurement)
    lines = list(read_backup(path))
    cut = flip_back(lines)
    if cut is not None:
        # The original corrected itself inside the period (e.g. the old parser was fixed): the
        # points from there on are already right and must stay as they are.
        stop = datetime.fromtimestamp(_point(lines[cut]).time_ns // 1000 / 1_000_000, UTC)
        period = Period(
            period.signature,
            period.start,
            stop.isoformat(),
            period.first_day,
            stop.date().isoformat(),
            period.voted_days,
            period.days,
            period.agreement,
        )
        lines = lines[:cut]
    start, stop_at = period.bounds()
    window = timedelta(days=EDGE_DAYS)
    _, before = _first_last(store.energy_points(period.signature, start - window, start))
    after, _ = _first_last(store.energy_points(period.signature, stop_at, stop_at + window))
    state = (
        edge_state(before, _point(lines[0]) if lines else None),
        edge_state(_point(lines[-1]) if lines else None, after) if cut is None else "cut",
    )
    if not allow_continuous_edges and "continuous" in state:
        raise EdgeError(
            f"edges {state}: the original counters carry on at an edge, swapping would create "
            "a jump; probably a false positive (check with the power values, or allow it)"
        )
    written = write_lines(store, (swapped(line) for line in lines))
    if written != len(lines):
        raise RuntimeError(f"wrote {written} points, expected {len(lines)}")
    record(store, period, "counters_swapped", written)
    return Result(
        period, written, path, verify(store, period), edges(store, period), cut is not None
    )


def restore(store: Store, path: Path) -> tuple[Period, int]:
    """Writes the original values of a backup back and records the restore."""
    with gzip.open(path, "rt", encoding="utf-8") as file:
        header = file.readline()
    if not header.startswith(HEADER):
        raise ValueError(f"{path} is not a fix_orientation backup")
    meta = dict(part.split("=", 1) for part in header.split()[4:])
    period = Period(meta["signature"], meta["from"], meta["to"], "", "", 0, 0, 0.0)
    written = write_lines(store, read_backup(path))
    record(store, period, "restored", written)
    return period, written
