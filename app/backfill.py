"""Pure backfill (补抄) planning and verification rules.

This module has no I/O so the optimization can be unit-tested directly.

Domain rule (same pairing rule as the rest of the service)
----------------------------------------------------------
For a trial with maximum lag ``L``, a moisture minute ``t`` enters the shared
sample set only when steam readings exist for every minute
``t, t-1, ..., t-L``.  All lag tiers share that one sample set.

Planning problem
----------------
The debugger picks a moisture review window of at most 120 minute points and
names at most 16 steam minutes that can still be recovered from the instrument
archive (``candidates``), plus a transcription quota ``quota`` (the maximum
number of *distinct* steam minutes to copy).  A steam minute shared by several
moisture points occupies exactly one quota slot.

The planner enumerates every candidate subset within the quota and chooses the
subset that recovers the most currently-blocked moisture points.  On equal
recovery it chooses the subset with the fewest copied minutes (and a
chronological tie-break for deterministic output).

Verification at commit time
---------------------------
Given the readings that are committed immediately before the batch takes
effect (which may already contain supplemental 补录 written while the plan was
being used), ``find_unrecovered_minutes`` reports every planned moisture minute
that still cannot form its complete lag window.  The commit layer rejects the
whole batch when that list is non-empty and names the offending time points.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Mapping, Sequence

WINDOW_MAX_MINUTES = 120
MAX_CANDIDATE_MINUTES = 16
MAX_COPY_QUOTA = 16

MINUTE_KEY_FMT = "%Y-%m-%dT%H:%M:00+00:00"
_STEP = timedelta(minutes=1)


def minute_key(value: datetime) -> str:
    """Canonical UTC minute key, identical to ``service.format_minute``."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime(MINUTE_KEY_FMT)


def as_utc_minute(value: datetime) -> datetime:
    """Normalize a datetime to UTC and reject sub-minute alignment."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if value.second or value.microsecond:
        raise ValueError("minute must be aligned to the minute")
    return value


@dataclass(frozen=True)
class ReviewWindow:
    """Inclusive range of whole UTC minutes ``[start, end]``."""

    start: datetime
    end: datetime

    @property
    def minute_count(self) -> int:
        return int((self.end - self.start).total_seconds() // 60) + 1

    def minutes(self) -> list[datetime]:
        return [self.start + _STEP * i for i in range(self.minute_count)]


@dataclass(frozen=True)
class CopyEntry:
    """One selected steam minute and the recovered moisture points it helps."""

    minute: datetime
    covers: tuple[datetime, ...]


@dataclass(frozen=True)
class PlanSelection:
    window: ReviewWindow
    quota: int
    candidates: tuple[datetime, ...]
    selected: tuple[datetime, ...]
    #: Moisture points newly brought into the sample by ``selected``.
    recovered: tuple[datetime, ...]
    #: Window moisture points that were already complete under the snapshot.
    already_sampled: tuple[datetime, ...]
    #: Window moisture points blocked by a missing steam minute that is not a
    #: named recoverable candidate (cannot be fixed by this plan).
    unrecoverable: tuple[datetime, ...]
    entries: tuple[CopyEntry, ...]


def _window_targets(
    window: ReviewWindow,
    max_lag: int,
    raw_steam: Mapping[str, float | None],
    raw_moisture: Mapping[str, float | None],
) -> tuple[
    tuple[datetime, ...],
    list[tuple[datetime, frozenset[datetime]]],
]:
    """Classify every moisture minute in the window.

    Returns ``(already_complete, blocked_targets)``; each blocked target carries
    the set of missing steam minutes blocking it under the snapshot.  A window
    moisture minute without a usable moisture reading is skipped entirely.
    """
    already: list[datetime] = []
    blocked: list[tuple[datetime, frozenset[datetime]]] = []

    for moisture_minute in window.minutes():
        if raw_moisture.get(minute_key(moisture_minute)) is None:
            # No usable moisture reading (absent or explicitly missing): not a
            # review target and never a sample regardless of steam.
            continue
        blockers: set[datetime] = set()
        for lag in range(max_lag + 1):
            steam_minute = moisture_minute - _STEP * lag
            if raw_steam.get(minute_key(steam_minute)) is None:
                blockers.add(steam_minute)
        if not blockers:
            already.append(moisture_minute)
        else:
            blocked.append((moisture_minute, frozenset(blockers)))

    return tuple(already), blocked


def plan_copy_list(
    *,
    window: ReviewWindow,
    max_lag: int,
    quota: int,
    candidates: Sequence[datetime],
    raw_steam: Mapping[str, float | None],
    raw_moisture: Mapping[str, float | None],
) -> PlanSelection:
    """Solve the quota-constrained maximum-recovery copy selection.

    ``raw_steam`` / ``raw_moisture`` are minute-keyed committed readings; a
    missing explicit marker and an absent row both appear as ``None``/absent.
    """
    if not (1 <= window.minute_count <= WINDOW_MAX_MINUTES):
        raise ValueError(
            f"review window must contain 1..{WINDOW_MAX_MINUTES} minute points"
        )
    if not (0 <= quota <= MAX_COPY_QUOTA):
        raise ValueError(f"copy quota must be between 0 and {MAX_COPY_QUOTA}")

    candidate_minutes = tuple(
        sorted({as_utc_minute(m) for m in candidates})
    )
    if len(candidate_minutes) > MAX_CANDIDATE_MINUTES:
        raise ValueError(
            f"at most {MAX_CANDIDATE_MINUTES} recoverable steam minutes are allowed"
        )
    candidate_index = {minute: i for i, minute in enumerate(candidate_minutes)}

    already, blocked_targets = _window_targets(
        window, max_lag, raw_steam, raw_moisture
    )

    # Split blocked targets into recoverable (every blocker named as candidate)
    # and unrecoverable (at least one blocker the archive list cannot supply).
    unrecoverable: list[datetime] = []
    masks: list[tuple[int, datetime, frozenset[datetime]]] = []
    for moisture_minute, blockers in blocked_targets:
        if all(blocker in candidate_index for blocker in blockers):
            mask = 0
            for blocker in blockers:
                mask |= 1 << candidate_index[blocker]
            masks.append((mask, moisture_minute, blockers))
        else:
            unrecoverable.append(moisture_minute)
    unrecoverable = tuple(sorted(unrecoverable))

    n = len(candidate_minutes)
    quota = min(quota, n)

    def tuple_for(mask: int) -> tuple[datetime, ...]:
        return tuple(
            candidate_minutes[i] for i in range(n) if mask & (1 << i)
        )

    best_mask = 0
    best_coverage = 0
    best_size = 0
    best_tuple: tuple[datetime, ...] = ()

    for selection_mask in range(1 << n):
        size = selection_mask.bit_count()
        if size > quota:
            continue
        coverage = 0
        for blocker_mask, _moisture, _blockers in masks:
            # All of the target's blocker minutes must be selected.
            if blocker_mask & ~selection_mask == 0:
                coverage += 1
        selected_tuple = tuple_for(selection_mask)
        if coverage > best_coverage or (
            coverage == best_coverage
            and (
                size < best_size
                or (size == best_size and selected_tuple < best_tuple)
            )
        ):
            best_mask = selection_mask
            best_coverage = coverage
            best_size = size
            best_tuple = selected_tuple

    selected = best_tuple
    selected_set = set(selected)
    recovered = tuple(
        sorted(
            moisture_minute
            for blocker_mask, moisture_minute, blockers in masks
            if blocker_mask & ~best_mask == 0
        )
    )
    recovered_set = set(recovered)

    entries: list[CopyEntry] = []
    for steam_minute in selected:
        covers = tuple(
            sorted(
                moisture_minute
                for moisture_minute, blockers in blocked_targets
                if moisture_minute in recovered_set
                and steam_minute in blockers
            )
        )
        entries.append(CopyEntry(minute=steam_minute, covers=covers))

    return PlanSelection(
        window=window,
        quota=quota,
        candidates=candidate_minutes,
        selected=selected,
        recovered=recovered,
        already_sampled=sorted(already),
        unrecoverable=unrecoverable,
        entries=tuple(entries),
    )


def find_unrecovered_minutes(
    expected_minutes: Sequence[datetime],
    max_lag: int,
    raw_moisture: Mapping[str, float | None],
    effective_steam: Mapping[str, float | None],
) -> list[datetime]:
    """Return the planned moisture minutes that still cannot enter the sample.

    Uses the effective steam map: committed DB values plus the values supplied
    by the commit for minutes the library did not already have.  A moisture
    minute is reported when its moisture reading is missing or when any steam
    minute in ``t..t-L`` has no usable value.  The result is sorted and
    de-duplicated.
    """
    bad: set[datetime] = set()
    for moisture_minute in expected_minutes:
        moisture_minute = as_utc_minute(moisture_minute)
        if raw_moisture.get(minute_key(moisture_minute)) is None:
            bad.add(moisture_minute)
            continue
        for lag in range(max_lag + 1):
            steam_minute = moisture_minute - _STEP * lag
            if effective_steam.get(minute_key(steam_minute)) is None:
                bad.add(moisture_minute)
                break
    return sorted(bad)
