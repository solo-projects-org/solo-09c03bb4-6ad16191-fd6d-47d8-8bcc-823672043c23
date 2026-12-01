"""Tests for the 补抄 (backfill copy) planning + commit workflow.

Covers the rules from the task:

* review window <= 120 minute points, at most 16 candidate steam minutes and
  an explicit copy quota;
* the shared all-lag sample rule drives recovery;
* a steam minute shared by several moisture points costs one quota slot;
* maximum recovered count wins, equal count -> fewer copied minutes;
* the plan is solved from committed readings and does not mutate them;
* commit re-checks against the readings current just before effect, lets
  library values win for minutes already filled (concurrent 补录), and rejects
  the whole batch naming any planned moisture point still unsampleable;
* success applies readings and the summary atomically.
"""

from __future__ import annotations

import math
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import service
from app.backfill import ReviewWindow, plan_copy_list
from app.db import MOISTURE, STEAM, Store

BASE = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def minute(offset: int) -> str:
    return (BASE + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00+00:00")


def dt(offset: int) -> datetime:
    return BASE + timedelta(minutes=offset)


def reading(offset: int, value: float | None = None, missing: bool = False) -> dict:
    payload: dict = {"minute": minute(offset), "missing": missing}
    if value is not None:
        payload["value"] = value
    return payload


def make_trial(client: TestClient, max_lag: int = 2, trial_id: str = "bf") -> None:
    response = client.post(
        "/trials", json={"trial_id": trial_id, "max_lag": max_lag}
    )
    assert response.status_code == 201, response.text


def full_recompute(store: Store, trial_id: str, max_lag: int):
    """Independent reference pairing over the raw readings table."""
    with store.snapshot() as conn:
        rows = conn.execute(
            "SELECT series, minute, value, missing FROM readings "
            "WHERE trial_id = ?",
            (trial_id,),
        ).fetchall()
    raw = {STEAM: {}, MOISTURE: {}}
    for row in rows:
        if not row["missing"]:
            raw[row["series"]][row["minute"]] = row["value"]
    count = 0
    steam_cols: list[list[float]] = [[] for _ in range(max_lag + 1)]
    moisture_vals: list[float] = []
    for moisture_minute in sorted(raw[MOISTURE]):
        t = datetime.fromisoformat(moisture_minute.replace("Z", "+00:00"))
        values = []
        for lag in range(max_lag + 1):
            key = (t - timedelta(minutes=lag)).strftime(
                "%Y-%m-%dT%H:%M:00+00:00"
            )
            if key not in raw[STEAM]:
                break
            values.append(raw[STEAM][key])
        else:
            count += 1
            moisture_vals.append(raw[MOISTURE][moisture_minute])
            for lag, value in enumerate(values):
                steam_cols[lag].append(value)

    def pearson(xs, ys):
        if len(xs) < 2:
            return None
        mx = sum(xs) / len(xs)
        my = sum(ys) / len(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        if sxx == 0 or syy == 0:
            return None
        return sxy / math.sqrt(sxx * syy)

    correlations = [pearson(col, moisture_vals) for col in steam_cols]
    return count, correlations


def gap_scenario(
    client: TestClient,
    *,
    max_lag: int = 2,
    window_lo: int = 10,
    window_hi: int = 40,
    gaps: tuple[int, ...] = (15,),
    trial_id: str = "bf",
    moisture_skip: tuple[int, ...] = (),
    steam_lo: int | None = None,
) -> None:
    """Write a full minute grid with the given steam gaps removed."""
    make_trial(client, max_lag=max_lag, trial_id=trial_id)
    lo = steam_lo if steam_lo is not None else window_lo - max_lag
    steam = [
        reading(i, 10.0 + i)
        for i in range(lo, window_hi + 1)
        if i not in gaps
    ]
    moisture = [
        reading(i, 5.0 + 0.1 * i)
        for i in range(window_lo, window_hi + 1)
        if i not in moisture_skip
    ]
    response = client.put(
        f"/trials/{trial_id}/readings",
        json={"steam_flow": steam, "moisture": moisture},
    )
    assert response.status_code == 200, response.text


def create_plan(
    client: TestClient,
    *,
    trial_id: str = "bf",
    lo: int = 10,
    hi: int = 40,
    candidates: list[int] | None = None,
    quota: int = 1,
    extra: dict | None = None,
):
    body: dict = {
        "window_start": minute(lo),
        "window_end": minute(hi),
        "candidate_steam_minutes": [minute(i) for i in (candidates or [15])],
        "copy_quota": quota,
    }
    if extra:
        body.update(extra)
    response = client.post(f"/trials/{trial_id}/backfill-plans", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def commit_plan(client: TestClient, trial_id: str, plan_id: str, values: list[dict]):
    return client.post(
        f"/trials/{trial_id}/backfill-plans/{plan_id}/commit",
        json={"steam_flow": values},
    )


# ---------------------------------------------------------------------------
# planning rules
# ---------------------------------------------------------------------------


def test_shared_steam_gap_recovers_multiple_points_but_uses_one_slot(client, store):
    gap_scenario(client, gaps=(15,))
    before = client.get("/trials/bf/analysis").json()
    # Only moisture 15,16,17 need steam minute 15 at L=2.
    assert before["sample_count"] == 28

    plan = create_plan(client, candidates=[15, 100, 101], quota=1)
    assert plan["plan_id"].startswith("bp-")
    assert plan["status"] == "planned"
    assert plan["max_lag"] == 2
    assert plan["copy_quota"] == 1
    assert plan["window_minute_count"] == 31
    assert plan["copied_minute_count"] == 1
    assert plan["selected_minutes"] == [minute(15)]
    assert plan["expected_recovered_minutes"] == [
        minute(15),
        minute(16),
        minute(17),
    ]
    assert plan["expected_recovered_count"] == 3
    assert plan["already_sampled_count"] == 28
    assert plan["unrecoverable_minutes"] == []
    assert plan["copy_list"] == [
        {
            "minute": minute(15),
            "covers": [minute(15), minute(16), minute(17)],
        }
    ]
    assert plan["snapshot_fingerprint"]

    # Planning is read-only with respect to readings and the summary.
    after_plan = client.get("/trials/bf/analysis").json()
    assert after_plan["sample_count"] == before["sample_count"] == 28
    with store.snapshot() as conn:
        plan_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM backfill_plans"
        ).fetchone()["n"]
        steam_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM readings WHERE trial_id='bf' "
            "AND series='steam_flow'"
        ).fetchone()["n"]
    assert plan_rows == 1
    # steam grid 8..40 minus one gap = 32 rows
    assert steam_rows == 32

    response = commit_plan(client, "bf", plan["plan_id"], [reading(15, 77.5)])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "committed"
    assert body["sample_count"] == 31
    assert body["written_minutes"] == [minute(15)]
    assert body["reused_from_database"] == []
    assert body["verified_recovered_minutes"] == plan[
        "expected_recovered_minutes"
    ]
    assert body["applied"] == {"steam_flow": 1, "moisture": 0}

    analysis = client.get("/trials/bf/analysis").json()
    assert analysis["sample_count"] == 31
    count, expected_corr = full_recompute(store, "bf", 2)
    assert count == 31
    assert [c["pearson"] for c in analysis["correlations"]] == pytest.approx(
        expected_corr, abs=1e-9
    )
    with store.snapshot() as conn:
        row = conn.execute(
            "SELECT value FROM readings WHERE trial_id='bf' AND series='steam_flow' "
            "AND minute=?",
            (minute(15),),
        ).fetchone()
    assert row["value"] == pytest.approx(77.5)

    fetched = client.get(f"/trials/bf/backfill-plans/{plan['plan_id']}").json()
    assert fetched["status"] == "committed"
    listed = client.get("/trials/bf/backfill-plans").json()
    assert len(listed) == 1 and listed[0]["plan_id"] == plan["plan_id"]


def test_quota_ranks_gaps_by_recovery_and_quota_binds(client):
    # L=3: gap 15 is shared by moisture 15..18 (4 points, all present);
    # gap 20 is shared by 20..23 but moisture 23 was never submitted (3).
    gap_scenario(
        client,
        max_lag=3,
        window_lo=10,
        window_hi=30,
        gaps=(15, 20),
        moisture_skip=(23,),
        trial_id="rank",
        steam_lo=7,
    )
    plan_one = create_plan(
        client, trial_id="rank", lo=10, hi=30, candidates=[15, 20], quota=1
    )
    assert plan_one["selected_minutes"] == [minute(15)]
    assert plan_one["expected_recovered_minutes"] == [
        minute(15),
        minute(16),
        minute(17),
        minute(18),
    ]

    plan_two = create_plan(
        client, trial_id="rank", lo=10, hi=30, candidates=[15, 20], quota=2
    )
    assert plan_two["selected_minutes"] == [minute(15), minute(20)]
    assert plan_two["expected_recovered_minutes"] == [
        minute(15),
        minute(16),
        minute(17),
        minute(18),
        minute(20),
        minute(21),
        minute(22),
    ]
    # Quota larger than useful candidates is clamped, and the operator may ask
    # for more than the candidate count without error.
    plan_all = create_plan(
        client, trial_id="rank", lo=10, hi=30, candidates=[15, 20], quota=16
    )
    assert plan_all["copy_quota"] == 2
    assert plan_all["copied_minute_count"] == 2


def test_tie_break_favors_fewer_copied_minutes():
    window = ReviewWindow(start=dt(10), end=dt(14))
    moisture = {minute(i): 1.0 for i in range(10, 15)}
    steam = {
        minute(i): 10.0 + i
        for i in range(9, 15)
        if i not in (12, 13)
    }
    candidates = [dt(12), dt(13), dt(9)]  # dt(9) already in the library

    selection = plan_copy_list(
        window=window,
        max_lag=1,
        quota=3,
        candidates=candidates,
        raw_steam=steam,
        raw_moisture=moisture,
    )
    # Recovery 3 is achievable with {12,13}; adding the already-present 9 does
    # not help, so the fewer-minute tie-break drops it.
    assert [m.strftime("%Y-%m-%dT%H:%M:00+00:00") for m in selection.selected] == [
        minute(12),
        minute(13),
    ]
    assert selection.recovered == (dt(12), dt(13), dt(14))

    single = plan_copy_list(
        window=window,
        max_lag=1,
        quota=1,
        candidates=[dt(12), dt(13)],
        raw_steam=steam,
        raw_moisture=moisture,
    )
    # {12} and {13} each recover exactly one point; chronological tie-break.
    assert single.selected == (dt(12),)
    assert single.recovered == (dt(12),)


def test_blocker_outside_candidates_is_reported_unrecoverable(client):
    # L=1 window 10..12; steam gaps at 11 and 12. Only minute 11 is named as
    # recoverable, so moisture 12 (also needing steam 12) is unrecoverable.
    gap_scenario(
        client,
        max_lag=1,
        window_lo=10,
        window_hi=12,
        gaps=(11, 12),
        trial_id="unrec",
        steam_lo=9,
    )
    plan = create_plan(
        client, trial_id="unrec", lo=10, hi=12, candidates=[11], quota=1
    )
    assert plan["selected_minutes"] == [minute(11)]
    assert plan["expected_recovered_minutes"] == [minute(11)]
    assert plan["unrecoverable_minutes"] == [minute(12)]


# ---------------------------------------------------------------------------
# validation and routing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"window_start": minute(0), "window_end": minute(120),
          "candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 422),
        ({"window_start": minute(0), "window_end": minute(119),
          "candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 201),
        ({"window_start": minute(0), "window_minutes": 120,
          "candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 201),
        ({"window": {"start": minute(0), "minutes": 120},
          "recoverable_steam_minutes": [minute(1)], "quota": 1}, 201),
        ({"window_start": minute(0), "window_end": minute(10),
          "candidate_steam_minutes": [minute(i) for i in range(17)],
          "copy_quota": 16}, 422),
        ({"window_start": minute(0), "window_end": minute(10),
          "candidate_steam_minutes": [minute(1)], "copy_quota": 17}, 422),
        ({"window_start": minute(10), "window_end": minute(1),
          "candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 422),
        ({"window_start": minute(0), "window_end": minute(10),
          "candidate_steam_minutes": [minute(1), minute(1)], "copy_quota": 1},
         422),
        ({"candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 422),
        ({"window_start": "2026-01-01T00:00:30Z", "window_end": minute(10),
          "candidate_steam_minutes": [minute(1)], "copy_quota": 1}, 422),
    ],
)
def test_plan_request_validation(client, payload, expected):
    make_trial(client, trial_id="val")
    response = client.post("/trials/val/backfill-plans", json=payload)
    assert response.status_code == expected, response.text


def test_unknown_trial_and_plan_are_404(client):
    response = client.post(
        "/trials/nope/backfill-plans",
        json={"window_start": minute(0), "window_end": minute(10),
              "candidate_steam_minutes": [minute(1)], "copy_quota": 1},
    )
    assert response.status_code == 404
    make_trial(client)
    assert client.get("/trials/bf/backfill-plans/nope").status_code == 404
    assert client.post(
        "/trials/bf/backfill-plans/nope/commit", json={"steam_flow": []}
    ).status_code == 404
    # A plan belonging to another trial is not reachable under this trial.
    gap_scenario(client, trial_id="other")
    plan = create_plan(client, trial_id="other")
    assert client.get(f"/trials/bf/backfill-plans/{plan['plan_id']}").status_code == 404


def test_commit_payload_must_match_plan_and_carry_values(client):
    gap_scenario(client, gaps=(15,))
    plan = create_plan(client, candidates=[15], quota=1)
    pid = plan["plan_id"]

    unknown = commit_plan(client, "bf", pid, [reading(16, 1.0)])
    assert unknown.status_code == 422

    duplicate = client.post(
        f"/trials/bf/backfill-plans/{pid}/commit",
        json={"values": [reading(15, 1.0), reading(15, 2.0)]},
    )
    assert duplicate.status_code == 422

    missing_marker = client.post(
        f"/trials/bf/backfill-plans/{pid}/commit",
        json={"values": [{"minute": minute(15), "missing": True}]},
    )
    assert missing_marker.status_code == 422

    # Alias field names and the singular/submit route work.
    ok = client.post(
        f"/trials/bf/backfill-plan/{pid}/submit",
        json={"values": [{"minute": minute(15), "value": 42.0}]},
    )
    assert ok.status_code == 200, ok.text
    again = commit_plan(client, "bf", pid, [reading(15, 43.0)])
    assert again.status_code == 409


def test_singular_route_and_alias_fields_create_plan(client):
    make_trial(client, trial_id="alias")
    response = client.post(
        "/trials/alias/backfill-plan",
        json={
            "start": minute(10),
            "end": minute(20),
            "recoverable_steam_minutes": [minute(15)],
            "budget": 1,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["window_start"] == minute(10)
    assert body["window_end"] == minute(20)
    assert body["candidate_minutes"] == [minute(15)]
    assert body["copy_quota"] == 1


# ---------------------------------------------------------------------------
# commit verification, rollback and the concurrent 补录 interleaving
# ---------------------------------------------------------------------------


def test_failed_verification_names_points_and_rolls_back_whole_batch(client, store):
    gap_scenario(client, gaps=(15, 25), window_hi=30)
    before = client.get("/trials/bf/analysis").json()
    assert before["sample_count"] == 15  # 21 moisture - 6 blocked

    plan = create_plan(
        client, lo=10, hi=30, candidates=[15, 25], quota=2
    )
    # Only transcribe minute 15; minute 25 is still missing in the library.
    response = commit_plan(client, "bf", plan["plan_id"], [reading(15, 1.0)])
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "backfill_verification_failed"
    assert body["unrecovered_minutes"] == [
        minute(25),
        minute(26),
        minute(27),
    ]

    # Whole batch rolled back: neither list minute was written and the summary
    # is unchanged.
    after = client.get("/trials/bf/analysis").json()
    assert after["sample_count"] == 15
    with store.snapshot() as conn:
        for offset in (15, 25):
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM readings WHERE trial_id='bf' "
                "AND series='steam_flow' AND minute=?",
                (minute(offset),),
            ).fetchone()
            assert row["n"] == 0
    fetched = client.get(f"/trials/bf/backfill-plans/{plan['plan_id']}").json()
    assert fetched["status"] == "planned"

    # Corrected retry with both measured values succeeds.
    retry = commit_plan(
        client,
        "bf",
        plan["plan_id"],
        [reading(15, 12.5), reading(25, 13.5)],
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["sample_count"] == 21
    assert client.get("/trials/bf/analysis").json()["sample_count"] == 21


def test_verification_against_drifted_readings_rejects_and_rolls_back(client, store):
    gap_scenario(client, gaps=(15,))
    plan = create_plan(client, candidates=[15], quota=1)

    # While the plan is being used, another 补录/edit marks steam minute 14
    # missing and it takes effect immediately.  Minute 15 is still a gap.
    drift = client.put(
        "/trials/bf/readings",
        json={"steam_flow": [reading(14, missing=True)]},
    )
    assert drift.status_code == 200
    drifted_count = drift.json()["sample_count"]
    # Missing 14 blocks 14..16; missing 15 blocks 15..17 -> four points out.
    assert drifted_count == 27

    response = commit_plan(client, "bf", plan["plan_id"], [reading(15, 50.0)])
    assert response.status_code == 422
    assert response.json()["unrecovered_minutes"] == [
        minute(15),
        minute(16),
    ]
    # The rejected commit must not have written minute 15 or changed summary.
    assert client.get("/trials/bf/analysis").json()["sample_count"] == 27
    with store.snapshot() as conn:
        row = conn.execute(
            "SELECT missing FROM readings WHERE trial_id='bf' "
            "AND series='steam_flow' AND minute=?",
            (minute(15),),
        ).fetchone()
    assert row is None  # minute 15 still has no row at all


def test_commit_meets_concurrent_supplement_and_uses_library_value(client, store):
    gap_scenario(client, gaps=(15, 25), window_hi=30)
    plan = create_plan(
        client, lo=10, hi=30, candidates=[15, 25], quota=2
    )

    # Same trial receives a supplemental recording for plan minute 15 before
    # the plan is committed; it takes effect right away.
    supplement = client.put(
        "/trials/bf/readings",
        json={"steam_flow": [reading(15, 111.0)]},
    )
    assert supplement.status_code == 200
    assert supplement.json()["sample_count"] == 18  # 15,16,17 recovered

    # The plan's transcribed value for minute 15 differs from the library
    # value; the library value must win ("已经补齐的分钟沿用库内值").
    response = commit_plan(
        client,
        "bf",
        plan["plan_id"],
        [reading(15, 999.0), reading(25, 222.0)],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "committed"
    assert body["reused_from_database"] == [minute(15)]
    assert body["written_minutes"] == [minute(25)]
    assert body["sample_count"] == 21

    with store.snapshot() as conn:
        v15 = conn.execute(
            "SELECT value FROM readings WHERE trial_id='bf' "
            "AND series='steam_flow' AND minute=?",
            (minute(15),),
        ).fetchone()["value"]
        v25 = conn.execute(
            "SELECT value FROM readings WHERE trial_id='bf' "
            "AND series='steam_flow' AND minute=?",
            (minute(25),),
        ).fetchone()["value"]
    assert v15 == pytest.approx(111.0)
    assert v25 == pytest.approx(222.0)

    analysis = client.get("/trials/bf/analysis").json()
    count, expected_corr = full_recompute(store, "bf", 2)
    assert count == 21
    assert [c["pearson"] for c in analysis["correlations"]] == pytest.approx(
        expected_corr, abs=1e-9
    )
    committed = client.get(
        f"/trials/bf/backfill-plans/{plan['plan_id']}"
    ).json()
    assert committed["status"] == "committed"
    assert committed["commit"]["reused_from_database"] == [minute(15)]
    assert committed["commit"]["written_minutes"] == [minute(25)]


def test_concurrent_supplement_and_commit_threads_keep_state_consistent(tmp_path):
    """Race the ordinary readings path against plan commit on one Store."""
    store = Store(str(tmp_path / "race.db"))
    errors: list[BaseException] = []
    try:
        service.create_trial(store, "race", 2)
        steam = [
            service.Reading(dt(i), 10.0 + i, False)
            for i in range(8, 31)
            if i not in (15, 25)
        ]
        moisture = [
            service.Reading(dt(i), 5.0 + 0.1 * i, False)
            for i in range(10, 31)
        ]
        service.apply_readings(store, "race", steam, moisture)
        plan = service.create_backfill_plan(
            store, "race", dt(10), dt(30), 2, [dt(15), dt(25)]
        )
        pid = plan["plan_id"]
        assert plan["selected_minutes"] == [minute(15), minute(25)]

        def supplement() -> None:
            try:
                service.apply_readings(
                    store, "race",
                    [service.Reading(dt(15), 111.0, False)], [],
                )
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        def commit() -> None:
            try:
                service.commit_backfill_plan(
                    store, "race", pid,
                    [
                        service.Reading(dt(15), 999.0, False),
                        service.Reading(dt(25), 222.0, False),
                    ],
                )
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        t1 = threading.Thread(target=supplement)
        t2 = threading.Thread(target=commit)
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)
        assert not errors, errors

        analysis = service.analyze(store, "race")
        count, expected = full_recompute(store, "race", 2)
        assert analysis["sample_count"] == count == 21
        assert [c["pearson"] for c in analysis["correlations"]] == pytest.approx(
            expected, abs=1e-9
        )
        final_plan = service.get_backfill_plan(store, "race", pid)
        assert final_plan["status"] == "committed"
        with store.snapshot() as conn:
            v15 = conn.execute(
                "SELECT value FROM readings WHERE trial_id='race' "
                "AND series='steam_flow' AND minute=?",
                (minute(15),),
            ).fetchone()["value"]
            v25 = conn.execute(
                "SELECT value FROM readings WHERE trial_id='race' "
                "AND series='steam_flow' AND minute=?",
                (minute(25),),
            ).fetchone()["value"]
        # The supplemental write always wins for minute 15 (either it lands
        # before commit and is reused, or after commit and overwrites).
        assert v15 == pytest.approx(111.0)
        assert v25 == pytest.approx(222.0)
    finally:
        store.close()
