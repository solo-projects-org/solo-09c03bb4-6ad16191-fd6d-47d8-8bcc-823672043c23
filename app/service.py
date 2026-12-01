"""Trial analysis business logic.

Pairing rule
------------
For a trial with maximum lag ``L`` (1..30 minutes), a moisture reading at minute
``t`` is usable only when steam-flow readings exist for every minute
``t, t-1, ..., t-L``.  The sample is the tuple

    (moisture[t], steam[t], steam[t-1], ..., steam[t-L])

so every lag uses exactly the same set of moisture minutes: the shared sample
count.  A reading that is marked missing counts as absent, exactly like a
minute with no record.

Mutation rule
-------------
Backfill, value change and mark-as-missing all go through ``apply_readings``.
For every mutated minute ``t`` only the raw records in ``[t - 1h, t + 1h]`` are
re-read (merged across a batch).  A steam reading at ``t`` can affect sample
minutes ``t..t+L``; a moisture reading only affects its own minute.  With
``L <= 30`` every raw minute those candidates need lies inside the one-hour
neighbourhood, so no wider raw scan is required.  The derived ``sample_points``
table is then refreshed for those candidates and the summary is recomputed from
it.  All of this happens in one transaction: if anything fails, the previous
readings and summary stay in force.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from .analytics import summarize
from .backfill import (
    ReviewWindow,
    as_utc_minute,
    find_unrecovered_minutes,
    plan_copy_list,
)
from .db import MOISTURE, SERIES, STEAM, Store

MINUTE_FMT = "%Y-%m-%dT%H:%M:00+00:00"
NEIGHBOURHOOD = timedelta(hours=1)


class TrialNotFound(Exception):
    pass


class TrialExists(Exception):
    pass


class BackfillPlanNotFound(Exception):
    pass


class BackfillPlanCommitted(Exception):
    pass


class BackfillPayloadError(Exception):
    """The commit payload does not match the plan's copy list."""


class BackfillVerificationFailed(Exception):
    """The merged state still leaves planned moisture points unsampleable."""

    def __init__(self, unrecovered_minutes: Sequence[datetime]) -> None:
        self.unrecovered_minutes = [
            format_minute(minute) for minute in sorted(unrecovered_minutes)
        ]
        super().__init__(
            "backfill verification failed: "
            f"{len(self.unrecovered_minutes)} planned moisture minute(s) "
            "cannot enter the shared sample"
        )


@dataclass(frozen=True)
class Reading:
    minute: datetime  # UTC, minute-aligned
    value: float | None
    missing: bool

    def __post_init__(self) -> None:
        minute = self.minute
        if minute.tzinfo is None:
            minute = minute.replace(tzinfo=timezone.utc)
        minute = minute.astimezone(timezone.utc)
        if minute.second or minute.microsecond:
            raise ValueError("minute must be aligned to the minute")
        object.__setattr__(self, "minute", minute)

    @property
    def key(self) -> str:
        return format_minute(self.minute)


def format_minute(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime(MINUTE_FMT)


def parse_minute_key(key: str) -> datetime:
    """Inverse of :func:`format_minute` (also accepts trailing ``Z``)."""
    return datetime.fromisoformat(key.replace("Z", "+00:00"))


def _now() -> str:
    return datetime.now(timezone.utc).strftime(MINUTE_FMT)


def create_trial(store: Store, trial_id: str, max_lag: int) -> dict[str, Any]:
    now = _now()
    with store.transaction() as conn:
        if store.fetch_trial(conn, trial_id) is not None:
            raise TrialExists(trial_id)
        store.insert_trial(conn, trial_id, max_lag, now)
    return {"trial_id": trial_id, "max_lag": max_lag, "created_at": now}


def get_trial(store: Store, trial_id: str) -> dict[str, Any]:
    with store.snapshot() as conn:
        row = store.fetch_trial(conn, trial_id)
    if row is None:
        raise TrialNotFound(trial_id)
    return {"trial_id": row["trial_id"], "max_lag": row["max_lag"],
            "created_at": row["created_at"]}


def _merge_windows(minutes: Iterable[datetime]) -> list[tuple[datetime, datetime]]:
    """Union of [minute - 1h, minute + 1h] neighbourhoods, merged."""
    intervals = sorted(
        (minute - NEIGHBOURHOOD, minute + NEIGHBOURHOOD) for minute in minutes
    )
    merged: list[list[datetime]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + timedelta(minutes=1):
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _read_neighbourhood_raw(
    store: Store,
    conn,
    trial_id: str,
    minutes: set[datetime],
) -> dict[str, dict[str, float | None]]:
    raw: dict[str, dict[str, float | None]] = {STEAM: {}, MOISTURE: {}}
    for start, end in _merge_windows(minutes):
        chunk = store.read_raw_window(
            conn, trial_id, format_minute(start), format_minute(end)
        )
        for series in SERIES:
            raw[series].update(chunk[series])
    return raw


def _candidate_sample_minutes(
    mutations: dict[str, set[datetime]], max_lag: int
) -> set[datetime]:
    """Sample minutes whose completeness may have changed."""
    candidates: set[datetime] = set()
    for minute in mutations[MOISTURE]:
        candidates.add(minute)
    for minute in mutations[STEAM]:
        for offset in range(max_lag + 1):
            candidates.add(minute + timedelta(minutes=offset))
    return candidates


def _rebuild_sample_points(
    store: Store,
    conn,
    trial_id: str,
    raw: dict[str, dict[str, float | None]],
    candidates: set[datetime],
    max_lag: int,
    now: str,
) -> None:
    if not candidates:
        return
    ordered = sorted(candidates)
    store.delete_sample_points(conn, trial_id, [format_minute(m) for m in ordered])
    step = timedelta(minutes=1)
    for minute in ordered:
        moisture = raw[MOISTURE].get(format_minute(minute))
        if moisture is None:  # absent record or explicitly missing
            continue
        steam_values: list[float] = []
        complete = True
        for lag in range(max_lag + 1):
            steam = raw[STEAM].get(format_minute(minute - lag * step))
            if steam is None:
                complete = False
                break
            steam_values.append(steam)
        if not complete:
            continue
        store.insert_sample_point(
            conn, trial_id, format_minute(minute), moisture, steam_values, now
        )


def _recompute_summary(
    store: Store, conn, trial_id: str, max_lag: int, now: str
) -> dict[str, Any]:
    rows = store.list_sample_points(conn, trial_id)
    samples = [(row["moisture"], json.loads(row["steam_json"])) for row in rows]
    count, correlations = summarize(samples, max_lag)
    store.update_summary(conn, trial_id, count, correlations, now)
    return {
        "sample_count": count,
        "correlations": [
            {"lag": lag, "pearson": value} for lag, value in enumerate(correlations)
        ],
        "updated_at": now,
    }


def _apply_mutations(
    store: Store,
    conn: sqlite3.Connection,
    trial_id: str,
    max_lag: int,
    steam_flow: Sequence[Reading],
    moisture: Sequence[Reading],
    now: str,
) -> dict[str, Any]:
    """Upsert raw readings and rebuild derived state inside the caller's txn.

    The caller owns the transaction and therefore the atomicity boundary; this
    helper only performs the writes, the bounded raw re-read, the sample-point
    refresh and the summary recomputation.  Returns the fresh summary fragment.
    """
    mutations: dict[str, set[datetime]] = {STEAM: set(), MOISTURE: set()}

    for series, readings in ((STEAM, steam_flow), (MOISTURE, moisture)):
        for reading in readings:
            store.upsert_reading(
                conn,
                trial_id,
                series,
                reading.key,
                None if reading.missing else reading.value,
                reading.missing,
                now,
            )
            mutations[series].add(reading.minute)

    # Candidates are computed before the raw window is read so that the
    # one-hour read always covers every candidate's full lag window.
    candidates = _candidate_sample_minutes(mutations, max_lag)
    all_minutes = mutations[STEAM] | mutations[MOISTURE]
    raw = _read_neighbourhood_raw(store, conn, trial_id, all_minutes)
    _rebuild_sample_points(store, conn, trial_id, raw, candidates, max_lag, now)
    return _recompute_summary(store, conn, trial_id, max_lag, now)


def apply_readings(
    store: Store,
    trial_id: str,
    steam_flow: Sequence[Reading],
    moisture: Sequence[Reading],
) -> dict[str, Any]:
    """Apply a batch of backfills / edits / missing marks atomically.

    Raises ``TrialNotFound`` when the trial does not exist.  On any exception
    the transaction rolls back, leaving both readings and summary untouched.
    """
    now = _now()
    with store.transaction() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        max_lag = int(trial["max_lag"])
        summary = _apply_mutations(
            store, conn, trial_id, max_lag, steam_flow, moisture, now
        )

    return {
        "trial_id": trial_id,
        "max_lag": max_lag,
        "applied": {
            "steam_flow": len(steam_flow),
            "moisture": len(moisture),
        },
        **summary,
    }


def analyze(store: Store, trial_id: str) -> dict[str, Any]:
    """Read the committed summary only; never touches the raw readings."""
    with store.snapshot() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        summary = store.fetch_summary(conn, trial_id)
    if summary is None:  # defensive: a trial always has a summary row
        raise TrialNotFound(trial_id)
    correlations = json.loads(summary["correlations_json"])
    return {
        "trial_id": trial_id,
        "max_lag": int(trial["max_lag"]),
        "sample_count": int(summary["sample_count"]),
        "correlations": [
            {"lag": lag, "pearson": None if value is None else float(value)}
            for lag, value in enumerate(correlations)
        ],
        "updated_at": summary["updated_at"],
    }


# ---------------------------------------------------------------------------
# Backfill (补抄) plans
# ---------------------------------------------------------------------------
#
# A plan is solved once against the readings committed at plan time and then
# persisted.  The operator transcribes the actual archive values for the
# plan's copy list and commits them by plan id.  Between planning and commit
# the same trial keeps accepting ordinary readings (``PUT /readings``); the
# commit therefore re-reads the current committed state, lets library values
# win for minutes that were filled in the meantime, simulates the merged
# result, and only then writes readings + summary in one transaction.


def _plan_output(record: dict[str, Any], status: str | None = None) -> dict[str, Any]:
    out = dict(record)
    if status is not None:
        out["status"] = status
    out["candidate_count"] = len(record["candidate_minutes"])
    out["copied_minute_count"] = len(record["selected_minutes"])
    out["expected_recovered_count"] = len(record["expected_recovered_minutes"])
    out["already_sampled_count"] = len(record["already_sampled_minutes"])
    out["unrecoverable_count"] = len(record["unrecoverable_minutes"])
    return out


def create_backfill_plan(
    store: Store,
    trial_id: str,
    window_start: datetime,
    window_end: datetime,
    copy_quota: int,
    candidates: Sequence[datetime],
) -> dict[str, Any]:
    """Solve and persist a maximum-recovery copy plan for a review window."""
    now = _now()
    plan_id = "bp-" + secrets.token_hex(10)
    start = as_utc_minute(window_start)
    end = as_utc_minute(window_end)
    window = ReviewWindow(start=start, end=end)
    candidate_minutes = [as_utc_minute(m) for m in candidates]

    with store.transaction() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        max_lag = int(trial["max_lag"])
        summary_row = store.fetch_summary(conn, trial_id)
        baseline_count = (
            int(summary_row["sample_count"]) if summary_row is not None else 0
        )

        # The decision only depends on the bounded span that can touch window
        # samples: the window itself plus L minutes of steam look-back.
        scan_start = start - timedelta(minutes=max_lag)
        raw = store.read_raw_window(
            conn,
            trial_id,
            format_minute(scan_start),
            format_minute(end),
        )
        # Fingerprint of the exact committed readings the plan was solved
        # against (audit trail for the "same submitted readings" basis).
        fingerprint = hashlib.sha256(
            json.dumps(
                raw, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()[:20]

        selection = plan_copy_list(
            window=window,
            max_lag=max_lag,
            quota=copy_quota,
            candidates=candidate_minutes,
            raw_steam=raw[STEAM],
            raw_moisture=raw[MOISTURE],
        )

        record: dict[str, Any] = {
            "plan_id": plan_id,
            "trial_id": trial_id,
            "status": "planned",
            "window_start": format_minute(selection.window.start),
            "window_end": format_minute(selection.window.end),
            "window_minute_count": selection.window.minute_count,
            "max_lag": max_lag,
            "copy_quota": selection.quota,
            "requested_copy_quota": int(copy_quota),
            "candidate_minutes": [format_minute(m) for m in selection.candidates],
            "copy_list": [
                {
                    "minute": format_minute(entry.minute),
                    "covers": [format_minute(m) for m in entry.covers],
                }
                for entry in selection.entries
            ],
            "selected_minutes": [format_minute(m) for m in selection.selected],
            "expected_recovered_minutes": [
                format_minute(m) for m in selection.recovered
            ],
            "already_sampled_minutes": [
                format_minute(m) for m in selection.already_sampled
            ],
            "unrecoverable_minutes": [
                format_minute(m) for m in selection.unrecoverable
            ],
            "baseline_sample_count": baseline_count,
            "snapshot_fingerprint": fingerprint,
            "created_at": now,
            "committed_at": None,
            "commit": None,
        }
        store.insert_backfill_plan(
            conn,
            plan_id,
            trial_id,
            record["window_start"],
            record["window_end"],
            max_lag,
            selection.quota,
            json.dumps(record),
            now,
        )

    return _plan_output(record)


def get_backfill_plan(
    store: Store, trial_id: str, plan_id: str
) -> dict[str, Any]:
    with store.snapshot() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        row = store.fetch_backfill_plan(conn, plan_id)
    if row is None or row["trial_id"] != trial_id:
        raise BackfillPlanNotFound(plan_id)
    record = json.loads(row["payload_json"])
    record["committed_at"] = row["committed_at"]
    if row["commit_json"]:
        record["commit"] = json.loads(row["commit_json"])
    return _plan_output(record, row["status"])


def list_backfill_plans(store: Store, trial_id: str) -> list[dict[str, Any]]:
    with store.snapshot() as conn:
        if store.fetch_trial(conn, trial_id) is None:
            raise TrialNotFound(trial_id)
        rows = store.list_backfill_plans(conn, trial_id)
    plans: list[dict[str, Any]] = []
    for row in rows:
        record = json.loads(row["payload_json"])
        record["committed_at"] = row["committed_at"]
        if row["commit_json"]:
            record["commit"] = json.loads(row["commit_json"])
        plans.append(_plan_output(record, row["status"]))
    return plans


def commit_backfill_plan(
    store: Store,
    trial_id: str,
    plan_id: str,
    submitted: Sequence[Reading],
) -> dict[str, Any]:
    """Verify a plan against current readings and apply its steam values.

    The verification simulates the batch over the readings committed before the
    batch takes effect.  Minutes of the copy list that the library already
    has (e.g. a concurrent 补录) keep their database value.  If any planned
    moisture point would still be unsampleable, :class:`BackfillVerificationFailed`
    is raised and the transaction rolls back the whole batch.
    """
    now = _now()
    with store.transaction() as conn:
        trial = store.fetch_trial(conn, trial_id)
        if trial is None:
            raise TrialNotFound(trial_id)
        row = store.fetch_backfill_plan(conn, plan_id)
        if row is None or row["trial_id"] != trial_id:
            raise BackfillPlanNotFound(plan_id)
        if row["status"] == "committed":
            raise BackfillPlanCommitted(plan_id)

        record = json.loads(row["payload_json"])
        max_lag = int(trial["max_lag"])
        selected_keys: list[str] = list(record["selected_minutes"])
        expected_keys: list[str] = list(record["expected_recovered_minutes"])
        selected_set = set(selected_keys)
        submitted_map = {reading.key: reading for reading in submitted}

        for reading in submitted:
            if reading.key not in selected_set:
                raise BackfillPayloadError(
                    f"submitted minute {reading.key} is not on plan "
                    f"{plan_id}'s copy list"
                )

        # Re-read the committed state now: this is the "回填生效前的读数".
        window_start = record["window_start"]
        window_end = record["window_end"]
        scan_start = format_minute(
            parse_minute_key(window_start) - timedelta(minutes=max_lag)
        )
        raw = store.read_raw_window(conn, trial_id, scan_start, window_end)
        steam: dict[str, float | None] = dict(raw[STEAM])
        moisture = raw[MOISTURE]

        to_write: list[Reading] = []
        reused_from_db: list[str] = []
        for key in selected_keys:
            db_value = steam.get(key)
            if db_value is not None:
                # Already filled by a concurrent 补录/edit: the library value
                # is authoritative and the transcribed payload value is not
                # written.
                reused_from_db.append(key)
                continue
            reading = submitted_map.get(key)
            if reading is not None and not reading.missing and reading.value is not None:
                steam[key] = reading.value
                to_write.append(Reading(reading.minute, reading.value, False))
            else:
                # No library value and no usable submitted value: leave the
                # minute missing so verification names every dependent point.
                steam[key] = None

        expected_minutes = [parse_minute_key(key) for key in expected_keys]
        unrecovered = find_unrecovered_minutes(
            expected_minutes, max_lag, moisture, steam
        )
        if unrecovered:
            # Nothing has been written yet; the transaction context rolls back
            # (and would roll back any later write) and the plan stays planned.
            raise BackfillVerificationFailed(unrecovered)

        # Verification passed: readings and the shared summary become visible
        # together through the same atomic mutation path as PUT /readings.
        summary = _apply_mutations(
            store, conn, trial_id, max_lag, to_write, [], now
        )
        commit_info = {
            "committed_at": now,
            "written_minutes": [reading.key for reading in to_write],
            "reused_from_database": reused_from_db,
            "submitted_minutes": [reading.key for reading in submitted],
            "verified_recovered_minutes": expected_keys,
        }
        store.mark_backfill_plan_committed(
            conn, plan_id, json.dumps(commit_info), now
        )

    return {
        "trial_id": trial_id,
        "max_lag": max_lag,
        "plan_id": plan_id,
        "status": "committed",
        "applied": {"steam_flow": len(to_write), "moisture": 0},
        "written_minutes": [reading.key for reading in to_write],
        "reused_from_database": reused_from_db,
        "verified_recovered_minutes": expected_keys,
        "copied_minute_count": len(selected_keys),
        **summary,
    }
