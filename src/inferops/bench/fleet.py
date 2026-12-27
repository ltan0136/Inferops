"""Offline sizing across hardware pools under a spend limit and replica failure."""

from __future__ import annotations

from itertools import product
from math import prod
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt

from inferops.bench.capacity import Objective, assess


class Pool(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1)
    run: str = Field(min_length=1)
    hourly_cents: PositiveInt
    available: int = Field(ge=1, le=100)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    target_rps: PositiveFloat
    hourly_budget_cents: PositiveInt
    utilization: float = Field(gt=0, le=1, default=0.8)
    tolerate_one_loss: bool = True
    objective: Objective
    pools: list[Pool] = Field(min_length=1, max_length=8)


def plan_fleet(path: Path) -> dict:
    """Enumerate small fleets exactly. A lost replica removes the largest single rate."""
    plan = Plan.model_validate_json(path.read_bytes())
    if len({p.name for p in plan.pools}) != len(plan.pools):
        raise ValueError("pool names must be unique")
    if prod(p.available + 1 for p in plan.pools) > 100_000:
        raise ValueError("more than 100000 fleet combinations")
    profiles = []
    rates = []
    workload = None
    for pool in plan.pools:
        run_dir = path.parent / pool.run
        report, scenario = assess(run_dir, plan.objective)
        signature = (scenario.target.model, scenario.request, scenario.load.request_timeout_seconds)
        if workload is not None and workload != signature:
            raise ValueError("all pools must serve the same model, request shape and timeout")
        workload = signature
        level = report["recommended_concurrency"]
        rate = next((r["goodput_rps"] for r in report["levels"] if r["concurrency"] == level), 0.0)
        rates.append(rate * plan.utilization)
        profiles.append(
            {
                "name": pool.name,
                "concurrency": level,
                "observed_goodput_rps": rate,
                "hourly_cents": pool.hourly_cents,
                "available": pool.available,
            }
        )

    cheapest = best = None
    ranges = [
        range(pool.available + 1) if rate else range(1)
        for pool, rate in zip(plan.pools, rates, strict=True)
    ]
    for counts in product(*ranges):
        cost = sum(p.hourly_cents * n for p, n in zip(plan.pools, counts, strict=True))
        if cost > plan.hourly_budget_cents:
            continue
        total = sum(rate * n for rate, n in zip(rates, counts, strict=True))
        largest = max((rate for rate, n in zip(rates, counts, strict=True) if n), default=0.0)
        usable = total - largest if plan.tolerate_one_loss else total
        item = {
            "replicas": {p.name: n for p, n in zip(plan.pools, counts, strict=True)},
            "hourly_cents": cost,
            "normal_rps": total,
            "protected_rps": usable,
        }
        rank = (cost, sum(counts), -usable, counts)
        if usable >= plan.target_rps and (cheapest is None or rank < cheapest[0]):
            cheapest = rank, item
        score = (-usable, cost, sum(counts), counts)
        if best is None or score < best[0]:
            best = score, item
    assert best is not None  # the empty fleet is affordable
    return {
        "target_rps": plan.target_rps,
        "hourly_budget_cents": plan.hourly_budget_cents,
        "utilization": plan.utilization,
        "tolerate_one_loss": plan.tolerate_one_loss,
        "objective": plan.objective.model_dump(),
        "profiles": profiles,
        "recommendation": cheapest[1] if cheapest else None,
        "best_affordable": best[1],
        "shortfall_rps": max(0.0, plan.target_rps - best[1]["protected_rps"]),
    }
