#!/usr/bin/env python3
"""Runnable demo for the 补抄 (backfill copy) plan API.

Walks the full two-phase workflow against the service started by Docker Compose
(or a local uvicorn):

1. create a trial with max_lag=2 and write a minute grid with two shared steam
   gaps (minutes 15 and 25 relative to 08:00);
2. ask for a copy plan over a 31-minute moisture review window, naming the two
   recoverable steam minutes and a quota of 2;
3. simulate a supplemental 补录 arriving while the plan is in use: minute 15 is
   written through the ordinary readings endpoint and takes effect;
4. commit the plan with transcribed values for the whole copy list (including a
   deliberately different value for minute 15, which must be ignored in favour
   of the library value);
5. print the resulting shared sample count and correlations.

Standard library only.

    python3 examples/backfill_demo.py                 # default http://127.0.0.1:8000
    python3 examples/backfill_demo.py http://host:8000
"""

from __future__ import annotations

import json
import math
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
TRIAL = "backfill-demo-2026-12-01"
MAX_LAG = 2
START = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
WINDOW_LO = 10
WINDOW_HI = 40
GAPS = (15, 25)


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE_URL + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def stamp(offset: int) -> str:
    return (START + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:00Z")


def steam_value(offset: int) -> float:
    return round(10.0 + 2.0 * math.sin(offset / 5.0), 4)


def main() -> None:
    status, body = call("GET", f"/trials/{TRIAL}")
    if status == 404:
        status, body = call("POST", "/trials", {"trial_id": TRIAL, "max_lag": MAX_LAG})
        if status != 201:
            raise SystemExit(f"could not create trial: {status} {body}")
        print("created trial:", json.dumps(body))
    elif status != 200:
        raise SystemExit(f"unexpected response: {status} {body}")
    else:
        print("reusing existing trial:", json.dumps(body))

    # Base grid: steam from WINDOW_LO-LAG so the first window minutes are
    # coverable, through WINDOW_HI.  The two gaps are (re)marked missing on
    # every run so the scenario is repeatable against a persistent volume.
    steam = [
        {"minute": stamp(i), "value": steam_value(i)}
        for i in range(WINDOW_LO - MAX_LAG, WINDOW_HI + 1)
        if i not in GAPS
    ]
    steam.extend({"minute": stamp(g), "missing": True} for g in GAPS)
    moisture = [
        {
            "minute": stamp(i),
            "value": round(5.0 + 0.4 * steam_value(i - 2) + 0.05 * (i % 3), 4),
        }
        for i in range(WINDOW_LO, WINDOW_HI + 1)
    ]
    status, body = call(
        "PUT",
        f"/trials/{TRIAL}/readings",
        {"steam_flow": steam, "moisture": moisture},
    )
    if status != 200:
        raise SystemExit(f"could not write readings: {status} {body}")
    print(
        "base readings applied; shared sample count:",
        body["sample_count"],
        "(gaps",
        [stamp(g) for g in GAPS],
        "each block",
        MAX_LAG + 1,
        "moisture minutes)",
    )

    plan_payload = {
        "window_start": stamp(WINDOW_LO),
        "window_end": stamp(WINDOW_HI),
        "candidate_steam_minutes": [stamp(g) for g in GAPS],
        "copy_quota": 2,
    }
    status, plan = call(
        "POST", f"/trials/{TRIAL}/backfill-plans", plan_payload
    )
    if status != 201:
        raise SystemExit(f"could not create plan: {status} {plan}")
    print("\n=== copy plan ===")
    print("plan_id:", plan["plan_id"])
    print("window:", plan["window_start"], "->", plan["window_end"],
          f"({plan['window_minute_count']} minute points)")
    print("quota:", plan["copy_quota"],
          "| distinct minutes to copy:", plan["copied_minute_count"])
    for entry in plan["copy_list"]:
        print(
            " copy", entry["minute"],
            "-> recovers", len(entry["covers"]), "points:",
            ", ".join(entry["covers"]),
        )
    print("expected recovered moisture points:",
          len(plan["expected_recovered_minutes"]))
    for minute in plan["expected_recovered_minutes"]:
        print("   +", minute)
    print("already sampled in window:", plan["already_sampled_count"],
          "| unrecoverable:", plan["unrecoverable_minutes"])

    # Simulate a supplemental recording landing while the plan is in use:
    # minute GAPS[0] is filled through the normal readings API and commits.
    fill_minute = GAPS[0]
    fill_value = steam_value(fill_minute)
    status, body = call(
        "PUT",
        f"/trials/{TRIAL}/readings",
        {"steam_flow": [{"minute": stamp(fill_minute), "value": fill_value}]},
    )
    if status != 200:
        raise SystemExit(f"supplemental 补录 failed: {status} {body}")
    print(
        f"\nsupplemental 补录 committed for {stamp(fill_minute)} "
        f"(library value {fill_value}); sample count now:",
        body["sample_count"],
    )

    # Commit the plan with the transcribed archive values.  The value for the
    # already-filled minute is intentionally different: the server must keep
    # the library value.  The other gap is actually written with its archive
    # reading, which keeps the designed two-minute lead relationship.
    commit_payload = {
        "steam_flow": [
            {"minute": stamp(GAPS[0]), "value": 99.99},
            {"minute": stamp(GAPS[1]), "value": steam_value(GAPS[1])},
        ]
    }
    status, committed = call(
        "POST",
        f"/trials/{TRIAL}/backfill-plans/{plan['plan_id']}/commit",
        commit_payload,
    )
    if status != 200:
        raise SystemExit(f"plan commit failed: {status} {committed}")
    print("\n=== commit result ===")
    print("status:", committed["status"],
          "| new shared sample count:", committed["sample_count"])
    print("written minutes:", committed["written_minutes"])
    print("reused from database (library value wins):",
          committed["reused_from_database"])

    status, analysis = call("GET", f"/trials/{TRIAL}/analysis")
    if status != 200:
        raise SystemExit(f"analysis fetch failed: {status} {analysis}")
    print("\n=== analysis ===")
    print(json.dumps(analysis, indent=2))
    best = max(
        (c for c in analysis["correlations"] if c["pearson"] is not None),
        key=lambda c: abs(c["pearson"]),
    )
    print(f"strongest lag: {best['lag']} minute(s), r = {best['pearson']:.4f}")


if __name__ == "__main__":
    main()
