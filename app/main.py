"""FastAPI application for single-trial lag-correlation analysis."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from . import service
from .backfill import MAX_CANDIDATE_MINUTES, WINDOW_MAX_MINUTES
from .db import Store
from .service import Reading, TrialExists, TrialNotFound


def align_minute(value: datetime) -> datetime:
    """Normalize a datetime to UTC and require whole-minute alignment."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    if value.second or value.microsecond:
        raise ValueError("minute must be aligned to the minute")
    return value


class TrialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    max_lag: int = Field(ge=1, le=30, description="max lag L in minutes, 1..30")


class ReadingIn(BaseModel):
    """One minute reading: either a value or an explicit missing marker."""

    model_config = ConfigDict(extra="forbid")

    minute: datetime
    value: float | None = None
    missing: bool = False

    @field_validator("minute")
    @classmethod
    def _minute_aligned(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if value.second or value.microsecond:
            raise ValueError("minute must be aligned to the minute")
        return value

    @model_validator(mode="after")
    def _value_xor_missing(self) -> "ReadingIn":
        if self.missing:
            if self.value is not None:
                raise ValueError("a missing reading must not carry a value")
        elif self.value is None:
            raise ValueError("a non-missing reading requires a value")
        elif not (-1e9 < self.value < 1e9):
            raise ValueError("value out of range")
        return self

    def to_reading(self) -> Reading:
        return Reading(
            minute=self.minute, value=self.value, missing=self.missing
        )


class ReadingsIn(BaseModel):
    """Backfill, value change and mark-as-missing all use this payload."""

    model_config = ConfigDict(extra="forbid")

    steam_flow: list[ReadingIn] = Field(default_factory=list)
    moisture: list[ReadingIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_duplicate_minutes(self) -> "ReadingsIn":
        for name, readings in (("steam_flow", self.steam_flow),
                               ("moisture", self.moisture)):
            minutes = [reading.minute for reading in readings]
            if len(minutes) != len(set(minutes)):
                raise ValueError(f"{name} contains duplicate minutes")
        return self


class Correlation(BaseModel):
    lag: int
    pearson: float | None


class SummaryOut(BaseModel):
    trial_id: str
    max_lag: int
    sample_count: int
    correlations: list[Correlation]
    updated_at: str


class TrialOut(BaseModel):
    trial_id: str
    max_lag: int
    created_at: str


class ReadingsOut(SummaryOut):
    applied: dict[str, int]


# ---------------------------------------------------------------------------
# Backfill (补抄) plan / commit models
# ---------------------------------------------------------------------------


class WindowIn(BaseModel):
    """Nested review window: ``start`` with either ``end`` or ``minutes``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    start: datetime
    end: datetime | None = None
    minutes: int | None = Field(default=None, ge=1, le=WINDOW_MAX_MINUTES)

    @field_validator("start", "end", mode="after")
    @classmethod
    def _align(cls, value: datetime | None) -> datetime | None:
        return None if value is None else align_minute(value)


class BackfillPlanIn(BaseModel):
    """Create a maximum-recovery copy plan.

    The primary field names are ``window_start``/``window_end``,
    ``candidate_steam_minutes`` and ``copy_quota``.  A few aliases are accepted
    for convenience (``start``/``end``, ``quota``/``budget``, ...) and the
    window may alternatively be supplied as a nested ``window`` object.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    window_start: datetime | None = Field(
        default=None,
        validation_alias=AliasChoices("window_start", "start", "start_time",
                                      "review_start", "moisture_start"),
    )
    window_end: datetime | None = Field(
        default=None,
        validation_alias=AliasChoices("window_end", "end", "end_time",
                                      "review_end", "moisture_end"),
    )
    window: WindowIn | None = Field(
        default=None,
        validation_alias=AliasChoices("window", "review_window",
                                      "moisture_window", "time_window"),
    )
    window_minutes: int | None = Field(
        default=None,
        ge=1,
        le=WINDOW_MAX_MINUTES,
        validation_alias=AliasChoices("window_minutes", "minutes",
                                      "duration_minutes", "review_minutes"),
    )
    candidate_steam_minutes: list[datetime] = Field(
        default_factory=list,
        max_length=MAX_CANDIDATE_MINUTES,
        validation_alias=AliasChoices(
            "candidate_steam_minutes",
            "recoverable_steam_minutes",
            "recoverable_minutes",
            "steam_minutes",
            "candidate_minutes",
            "candidates",
            "steam_gaps",
            "missing_steam_minutes",
        ),
    )
    copy_quota: int | None = Field(
        default=None,
        ge=0,
        le=16,
        validation_alias=AliasChoices(
            "copy_quota", "quota", "budget", "copy_budget",
            "max_copy", "max_copies", "copy_limit", "max_minutes",
        ),
    )

    @field_validator("window_start", "window_end", mode="after")
    @classmethod
    def _align_window_edges(cls, value: datetime | None) -> datetime | None:
        return None if value is None else align_minute(value)

    @field_validator("candidate_steam_minutes", mode="after")
    @classmethod
    def _align_candidates(cls, values: list[datetime]) -> list[datetime]:
        return [align_minute(value) for value in values]

    @model_validator(mode="after")
    def _resolve_and_check(self) -> "BackfillPlanIn":
        if self.window is not None:
            start = self.window.start
            end = self.window.end
            if end is None:
                if self.window.minutes is None:
                    raise ValueError(
                        "window needs either 'end' or 'minutes'"
                    )
                end = start + timedelta(minutes=self.window.minutes - 1)
            elif self.window.minutes is not None:
                expected_end = start + timedelta(
                    minutes=self.window.minutes - 1
                )
                if end != expected_end:
                    raise ValueError(
                        "window 'end' and 'minutes' disagree"
                    )
            self.window_start = start
            self.window_end = end

        if self.window_start is None or self.window_end is None:
            if self.window_minutes is not None and self.window_start is not None:
                self.window_end = self.window_start + timedelta(
                    minutes=self.window_minutes - 1
                )
            else:
                raise ValueError(
                    "window_start and window_end (or a nested 'window' / "
                    "window_minutes) are required"
                )
        if self.window_end < self.window_start:
            raise ValueError("window_end must not be before window_start")
        minute_count = (
            int((self.window_end - self.window_start).total_seconds() // 60) + 1
        )
        if minute_count > WINDOW_MAX_MINUTES:
            raise ValueError(
                f"review window covers {minute_count} minute points; "
                f"at most {WINDOW_MAX_MINUTES} are allowed"
            )

        candidates = self.candidate_steam_minutes
        if len(candidates) > MAX_CANDIDATE_MINUTES:
            raise ValueError(
                f"at most {MAX_CANDIDATE_MINUTES} recoverable steam minutes "
                "may be supplied"
            )
        if len(set(candidates)) != len(candidates):
            raise ValueError(
                "candidate_steam_minutes contains duplicate minutes"
            )

        if self.copy_quota is None:
            # Default budget: transcribe every named recoverable minute.
            self.copy_quota = min(16, len(candidates))
        return self


class BackfillCommitIn(BaseModel):
    """Actual steam values transcribed against a plan's copy list."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    steam_flow: list[ReadingIn] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "steam_flow",
            "values",
            "readings",
            "items",
            "entries",
            "actual_values",
            "copied_values",
            "copy_values",
        ),
    )

    @model_validator(mode="after")
    def _require_actual_values(self) -> "BackfillCommitIn":
        minutes: list[datetime] = []
        for item in self.steam_flow:
            if item.missing or item.value is None:
                raise ValueError(
                    "commit entries must carry actual steam values, "
                    "not missing markers"
                )
            minutes.append(item.minute)
        if len(minutes) != len(set(minutes)):
            raise ValueError("commit steam minutes contain duplicates")
        return self


class CopyEntryOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    minute: str
    covers: list[str] = Field(default_factory=list)


class BackfillPlanOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    plan_id: str
    trial_id: str
    status: str
    window_start: str
    window_end: str
    window_minute_count: int
    max_lag: int
    copy_quota: int
    candidate_minutes: list[str]
    copy_list: list[CopyEntryOut]
    selected_minutes: list[str]
    expected_recovered_minutes: list[str]
    already_sampled_minutes: list[str]
    unrecoverable_minutes: list[str]
    snapshot_fingerprint: str
    created_at: str


class BackfillCommitOut(SummaryOut):
    plan_id: str
    status: str
    applied: dict[str, int]
    written_minutes: list[str]
    reused_from_database: list[str]
    verified_recovered_minutes: list[str]
    copied_minute_count: int


def get_store(request: Request) -> Store:
    return request.app.state.store


StoreDep = Annotated[Store, Depends(get_store)]


def create_app(store: Store | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if store is not None:
            app.state.store = store
            app.state.owns_store = False
        else:
            app.state.store = Store(
                os.environ.get("DB_PATH", "./data/trial.db")
            )
            app.state.owns_store = True
        try:
            yield
        finally:
            if app.state.owns_store:
                app.state.store.close()

    app = FastAPI(
        title="Paper machine trial lag analysis",
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/trials", response_model=TrialOut, status_code=status.HTTP_201_CREATED)
    def create_trial(payload: TrialCreate, store: StoreDep) -> dict:
        try:
            return service.create_trial(store, payload.trial_id, payload.max_lag)
        except TrialExists:
            raise HTTPException(
                status_code=409,
                detail=f"trial '{payload.trial_id}' already exists",
            )

    @app.get("/trials/{trial_id}", response_model=TrialOut)
    def get_trial(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.get_trial(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.put("/trials/{trial_id}/readings", response_model=ReadingsOut)
    def put_readings(
        trial_id: str, payload: ReadingsIn, store: StoreDep
    ) -> dict:
        try:
            return service.apply_readings(
                store,
                trial_id,
                [reading.to_reading() for reading in payload.steam_flow],
                [reading.to_reading() for reading in payload.moisture],
            )
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    @app.get("/trials/{trial_id}/analysis", response_model=SummaryOut)
    def analysis(trial_id: str, store: StoreDep) -> dict:
        try:
            return service.analyze(store, trial_id)
        except TrialNotFound:
            raise HTTPException(status_code=404, detail=f"trial '{trial_id}' not found")

    # -- backfill (补抄) plans -------------------------------------------

    @app.post(
        "/trials/{trial_id}/backfill-plans",
        response_model=BackfillPlanOut,
        status_code=status.HTTP_201_CREATED,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plan",
        response_model=BackfillPlanOut,
        status_code=status.HTTP_201_CREATED,
    )
    @app.post(
        "/trials/{trial_id}/backfill",
        response_model=BackfillPlanOut,
        status_code=status.HTTP_201_CREATED,
    )
    def create_backfill_plan(
        trial_id: str, payload: BackfillPlanIn, store: StoreDep
    ) -> dict:
        try:
            return service.create_backfill_plan(
                store,
                trial_id,
                payload.window_start,
                payload.window_end,
                payload.copy_quota,
                payload.candidate_steam_minutes,
            )
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.get(
        "/trials/{trial_id}/backfill-plans",
        response_model=list[BackfillPlanOut],
    )
    def list_backfill_plans(trial_id: str, store: StoreDep) -> list[dict]:
        try:
            return service.list_backfill_plans(store, trial_id)
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )

    @app.get(
        "/trials/{trial_id}/backfill-plans/{plan_id}",
        response_model=BackfillPlanOut,
    )
    @app.get(
        "/trials/{trial_id}/backfill-plan/{plan_id}",
        response_model=BackfillPlanOut,
    )
    def get_backfill_plan(
        trial_id: str, plan_id: str, store: StoreDep
    ) -> dict:
        try:
            return service.get_backfill_plan(store, trial_id, plan_id)
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except service.BackfillPlanNotFound:
            raise HTTPException(
                status_code=404, detail=f"backfill plan '{plan_id}' not found"
            )

    @app.post(
        "/trials/{trial_id}/backfill-plans/{plan_id}/commit",
        response_model=BackfillCommitOut,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plans/{plan_id}/submit",
        response_model=BackfillCommitOut,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plans/{plan_id}/apply",
        response_model=BackfillCommitOut,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plan/{plan_id}/commit",
        response_model=BackfillCommitOut,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plan/{plan_id}/submit",
        response_model=BackfillCommitOut,
    )
    @app.post(
        "/trials/{trial_id}/backfill-plan/{plan_id}/apply",
        response_model=BackfillCommitOut,
    )
    def commit_backfill_plan(
        trial_id: str,
        plan_id: str,
        payload: BackfillCommitIn,
        store: StoreDep,
    ) -> dict | JSONResponse:
        try:
            return service.commit_backfill_plan(
                store,
                trial_id,
                plan_id,
                [reading.to_reading() for reading in payload.steam_flow],
            )
        except TrialNotFound:
            raise HTTPException(
                status_code=404, detail=f"trial '{trial_id}' not found"
            )
        except service.BackfillPlanNotFound:
            raise HTTPException(
                status_code=404, detail=f"backfill plan '{plan_id}' not found"
            )
        except service.BackfillPlanCommitted:
            raise HTTPException(
                status_code=409,
                detail=f"backfill plan '{plan_id}' has already been committed",
            )
        except service.BackfillPayloadError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except service.BackfillVerificationFailed as exc:
            # Whole batch rejected and rolled back; name every time point that
            # would still be missing a complete lag window.
            return JSONResponse(
                status_code=422,
                content={
                    "code": "backfill_verification_failed",
                    "message": str(exc),
                    "unrecovered_minutes": exc.unrecovered_minutes,
                },
            )

    return app


app = create_app()
