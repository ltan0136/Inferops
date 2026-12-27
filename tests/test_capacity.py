from __future__ import annotations

import json
from pathlib import Path

import pytest

from inferops.bench.capacity import Objective, capacity
from inferops.bench.fleet import plan_fleet
from inferops.cli import main


def save(path: Path, counts: list[int]) -> None:
    levels = []
    requests = []
    for level, count in enumerate(counts, 1):
        levels.append(
            dict(concurrency=level, requests_ok=count, requests_failed=0, window_seconds=2)
        )
        requests.extend(
            dict(concurrency=level, started_at=0, first_token_at=0.125, finished_at=0.5, error=None)
            for _ in range(count)
        )
    scenario = dict(
        name="test",
        target={"model": "m"},
        load={"concurrency": list(range(1, len(levels) + 1)), "duration_seconds": 2},
    )
    (path / "summary.json").write_text(
        json.dumps(dict(run={"complete": True}, scenario=scenario, levels=levels)), encoding="utf-8"
    )
    write_records(path, requests)


def write_records(path: Path, rows: list[dict]) -> None:
    (path / "requests.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def objective() -> Objective:
    return Objective(ttft_ms=125, latency_ms=500, min_fraction=0.8, min_requests=2)


def test_joint_target_and_failure_denominator(tmp_path: Path) -> None:
    save(tmp_path, [2, 5])
    summary = tmp_path / "summary.json"
    data = json.loads(summary.read_bytes())
    data["levels"][1].update(requests_ok=4, requests_failed=1)
    summary.write_text(json.dumps(data), encoding="utf-8")
    rows = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_bytes().splitlines()]
    rows[2].update(error="unavailable")
    rows[3].update(first_token_at=None)
    rows[4].update(first_token_at=0.2, finished_at=1)
    rows[5].update(finished_at=1)
    write_records(tmp_path, rows)
    report = capacity(tmp_path, objective())
    assert report["recommended_concurrency"] == 1
    row = report["levels"][1]
    assert row["goodput_rps"] == 0.5
    assert row["fraction"] == 1 / 5
    for key in ("good", "slow_first_token", "slow_completion", "failed", "missing_token"):
        assert row[key] == 1


def test_highest_goodput_ties_and_small_samples(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save(tmp_path, [1, 5, 5, 2])
    args = ["capacity", "--run", str(tmp_path), "--ttft-ms", "125", "--latency-ms", "500"]
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["recommended_concurrency"] is None
    assert main([*args, "--min-requests", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["recommended_concurrency"] == 2
    assert main([*args, "--min-fraction", "nan"]) == 1


@pytest.mark.parametrize(
    "fault", ["incomplete", "truncated", "bad-time", "unknown", "error-count", "window"]
)
def test_refuse_inconsistent_runs(tmp_path: Path, fault: str) -> None:
    save(tmp_path, [3, 4])
    summary = tmp_path / "summary.json"
    data = json.loads(summary.read_bytes())
    rows = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_bytes().splitlines()]
    if fault == "incomplete":
        data["run"]["complete"] = False
    elif fault == "truncated":
        rows.pop()
    elif fault == "bad-time":
        rows[0]["first_token_at"] = 1.0
    elif fault == "unknown":
        rows[0]["concurrency"] = 7
    elif fault == "error-count":
        rows[0]["error"] = "timeout"
    else:
        data["levels"][0]["window_seconds"] = 1
    summary.write_text(json.dumps(data), encoding="utf-8")
    write_records(tmp_path, rows)
    with pytest.raises(ValueError):
        capacity(tmp_path, objective())


def test_mixed_fleet_protects_against_largest_replica_loss(tmp_path: Path) -> None:
    pools = []
    for name, count, cost, available in [("large", 10, 9, 1), ("small", 6, 5, 2)]:
        (tmp_path / name).mkdir()
        save(tmp_path / name, [count])
        pools.append(dict(name=name, run=name, available=available, hourly_cents=cost))
    plan = dict(
        pools=pools,
        objective=objective().model_dump(),
        utilization=1,
        target_rps=6,
        hourly_budget_cents=19,
    )
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    result = plan_fleet(path)
    assert result["recommendation"]["replicas"] == {"large": 1, "small": 2}
    assert result["recommendation"]["protected_rps"] == 6
    path.write_text(json.dumps({**plan, "hourly_budget_cents": 18}), encoding="utf-8")
    assert main(["fleet", "--plan", str(path)]) == 2
    assert plan_fleet(path)["shortfall_rps"] == 3
    path.write_text(json.dumps({**plan, "tolerate_one_loss": False}), encoding="utf-8")
    assert plan_fleet(path)["recommendation"]["hourly_cents"] == 10
    s = tmp_path / "large" / "summary.json"
    summary = json.loads(s.read_bytes())
    summary["scenario"]["target"]["model"] = "other"
    s.write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(ValueError, match="same model"):
        plan_fleet(path)
