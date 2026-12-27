"""Replay a saved sweep against a joint TTFT and end-to-end latency objective."""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt

from inferops.bench.scenario import Scenario


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    concurrency: PositiveInt
    started_at: float
    finished_at: float
    first_token_at: float | None
    error: str | None

    def outcome(self, ttft_ms: float, latency_ms: float) -> str:
        first = self.first_token_at
        if self.finished_at < self.started_at or (
            first is not None and not self.started_at <= first <= self.finished_at
        ):
            raise ValueError("inconsistent request timestamps")
        if self.error is not None:
            return "failed"
        if first is None:
            return "missing_token"
        if (first - self.started_at) * 1000 > ttft_ms:
            return "slow_first_token"
        if (self.finished_at - self.started_at) * 1000 > latency_ms:
            return "slow_completion"
        return "good"


class _Level(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    concurrency: PositiveInt
    requests_ok: int = Field(ge=0)
    requests_failed: int = Field(ge=0)
    window_seconds: PositiveFloat


class _Run(BaseModel):
    model_config = ConfigDict(strict=True)
    complete: bool
    stopped_because: Literal[None] = None


class _Sweep(BaseModel):
    run: _Run
    scenario: Scenario
    levels: list[_Level]


class Objective(BaseModel):
    """All thresholds are inclusive. Missing tokens and errors always miss the objective."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="forbid")
    ttft_ms: PositiveFloat
    latency_ms: PositiveFloat
    min_fraction: float = Field(gt=0, le=1)
    min_requests: PositiveInt


def capacity(run_dir: Path, objective: Objective) -> dict:
    return assess(run_dir, objective)[0]


def assess(run_dir: Path, objective: Objective) -> tuple[dict, Scenario]:
    """Return the highest observed compliant request rate, without interpolating levels."""
    sweep = _Sweep.model_validate_json((run_dir / "summary.json").read_bytes())
    load = sweep.scenario.load
    if not sweep.run.complete or [s.concurrency for s in sweep.levels] != load.concurrency:
        raise ValueError("a complete sweep of the configured levels is required")
    counts: dict[int, Counter[str]] = {level: Counter() for level in load.concurrency}
    with (run_dir / "requests.jsonl").open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            try:
                record = _Record.model_validate_json(line)
                if record.concurrency not in counts:
                    raise ValueError("unknown concurrency")
                outcome = record.outcome(objective.ttft_ms, objective.latency_ms)
            except ValueError as exc:
                raise ValueError(f"invalid request at line {number}") from exc
            counts[record.concurrency][outcome] += 1

    rows = []
    for level in sweep.levels:
        c = counts[level.concurrency]
        total = c.total()
        if (
            total != level.requests_ok + level.requests_failed
            or c["failed"] != level.requests_failed
            or level.window_seconds != load.duration_seconds
            or total == 0
        ):
            raise ValueError(f"summary mismatch at concurrency {level.concurrency}")
        goodput = c["good"] / level.window_seconds
        if not math.isfinite(goodput):
            raise ValueError("unrepresentable goodput")
        rows.append(
            {
                "concurrency": level.concurrency,
                "requests": total,
                "good": c["good"],
                "failed": c["failed"],
                "missing_token": c["missing_token"],
                "slow_first_token": c["slow_first_token"],
                "slow_completion": c["slow_completion"],
                "fraction": c["good"] / total,
                "goodput_rps": goodput,
                "eligible": total >= objective.min_requests
                and c["good"] / total >= objective.min_fraction,
            }
        )
    winner = max(
        (row for row in rows if row["eligible"]),
        key=lambda row: (row["goodput_rps"], -row["concurrency"]),
        default=None,
    )
    return {
        "scenario": sweep.scenario.name,
        "model": sweep.scenario.target.model,
        "objective": objective.model_dump(),
        "recommended_concurrency": winner["concurrency"] if winner else None,
        "levels": rows,
    }, sweep.scenario
