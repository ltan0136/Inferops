<p align="center"><a href="README.zh-CN.md">简体中文</a> · <strong>English</strong></p>

<h1 align="center">
  <img src="assets/inferops-wordmark.png" width="480" alt="InferOps — A squirrel holds a processor with its tail curled into a circuit">
</h1>

[![ci](https://github.com/ltan0136/inferops/actions/workflows/ci.yml/badge.svg)](https://github.com/ltan0136/inferops/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
![license](https://img.shields.io/badge/license-MIT-green)

**A mini inference cloud on a single GPU.** Serve an LLM with vLLM on Kubernetes, then measure
it, route it and keep it up, with numbers anyone can reproduce.

InferOps is the platform layer under [SwarmOps](https://github.com/ltan0136/swarmops): SwarmOps
produces agent traffic, InferOps serves the model behind it.

**Status: v0.1, the first part of milestone M1.** What works today:

- **Serving:** Kubernetes manifests for vLLM on a one-GPU k3s node, with a pinned image, a
  rollout that releases the GPU first, and a startup probe sized for the first model download.
- **Benchmarking:** `inferops bench`, a closed-loop load generator that sweeps concurrency and
  reports TTFT, TPOT, latency percentiles and throughput.
- **Runs without a GPU:** a mock OpenAI-compatible server drives the whole benchmark path in
  tests and CI.

Results from the RTX 5090 are not published yet. They arrive with the first M1 report.

## Architecture

Solid lines are what v0.1 runs. Dashed parts are planned (see the [roadmap](docs/roadmap.md)).

```mermaid
flowchart TB
    load(["Load: inferops bench, GuideLLM, SwarmOps traffic"])
    gw["M2: gateway and smart routing"]
    engine["M1: vLLM engine"]
    sched["M3: scheduling and GPU sharing"]
    gpu[("One GPU: RTX 5090")]
    obs["M4: observability and failure drills"]

    load -->|v0.1| engine
    load -.-> gw
    gw -.-> engine
    engine --> gpu
    sched -.-> gpu
    obs -.-> engine

    classDef planned stroke-dasharray: 5 5
    class gw,sched,obs planned
```

## Quickstart (no GPU)

```bash
python -m venv .venv && source .venv/bin/activate
make install
make bench-smoke
```

`make bench-smoke` starts the mock server in-process, sweeps concurrency from 1 to 16 and
writes the run to `results/`. The mock serves 8 requests at once, so the table shows the shape
a saturated engine produces: throughput stops growing and time to first token climbs.

Output of one run (latencies in milliseconds):

| concurrency | req/s | output tok/s | TTFT p50 | TTFT p99 | TPOT p50 | TPOT p99 | latency p50 | latency p99 | failed |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4.00 | 80.0 | 53.1 | 54.2 | 10.5 | 10.6 | 252.2 | 254.1 | 0 |
| 2 | 8.00 | 160.0 | 53.6 | 54.6 | 10.5 | 10.7 | 253.3 | 256.7 | 0 |
| 4 | 16.00 | 320.0 | 54.3 | 56.1 | 10.7 | 10.8 | 257.4 | 259.9 | 0 |
| 8 | 32.00 | 640.0 | 57.4 | 60.3 | 11.1 | 11.3 | 267.8 | 273.8 | 0 |
| 16 | 32.00 | 640.0 | 310.7 | 314.2 | 11.4 | 11.6 | 527.0 | 532.2 | 0 |

These numbers describe the mock, not a model. Going from 8 to 16 streams adds no throughput
and multiplies TTFT by about five: the extra requests are waiting in the queue.

The mock's timings are exact and throughput counts whole requests in a 3 s window, so a level
can come out one request per stream lower on another run (29.33 instead of 32.00 at 8 streams).
[docs/metrics.md](docs/metrics.md#per-concurrency-level) explains why.

## Run it on a GPU

1. Prepare the node: [deploy/README.md](deploy/README.md) (NVIDIA Container Toolkit, k3s,
   device plugin).
2. Deploy vLLM and wait for the model to load:

   ```bash
   make deploy-vllm
   ```

3. Benchmark it:

   ```bash
   make port-forward     # terminal 1
   make bench            # terminal 2
   ```

On the host, InferOps listens on `localhost:8002`, leaving `localhost:8000` available
for the SwarmOps API. To use another host port, pass the same `INFEROPS_PORT` to both
commands, e.g. `make port-forward INFEROPS_PORT=8012` and `make bench INFEROPS_PORT=8012`.

Each run writes `summary.md`, `summary.csv`, `summary.json` and the raw `requests.jsonl` to
`results/<scenario>-<utc-time>/`. `summary.json` also records the `inferops` version, the start
time and the vLLM version the server reports. If a level fails or you press Ctrl-C, the levels
already finished are still written and marked as an incomplete run. The scenario is a YAML
file: [bench/scenarios/baseline.yaml](bench/scenarios/baseline.yaml).

## What the benchmark measures

| Metric | Definition |
| --- | --- |
| TTFT | request sent → first streamed token |
| TPOT | (end of stream − first token) / (output tokens − 1) |
| Latency | request sent → end of stream |
| Throughput | successful requests started in the measurement window, and their output tokens, per second of the window |

Exact definitions, the matching vLLM server metrics and the known limits of a closed-loop test
are in [docs/metrics.md](docs/metrics.md).

Four choices keep the numbers honest:

- Every prompt starts with a unique marker, so the prefix cache cannot make the server look
  faster than it is.
- Token counts come from the server's usage block. If a server sends none, the report says the
  counts are estimated.
- A failed request is counted as failed and never enters latency or throughput. A level with
  no successful request stops the run.
- Throughput is divided by the measurement window, not by the time to the last completion, so
  the drain at the end of each level does not bend the curve down past saturation.

## Pick a concurrency under a latency objective

```sh
inferops bench --scenario bench/scenarios/smoke.yaml --spawn-mock --out results/example
inferops capacity --run results/example --ttft-ms 150 --latency-ms 1000 --min-fraction 0.95 --min-requests 10
```

Replays saved requests offline. A good request must succeed and meet **both** deadlines. Each miss is counted once, in order of error, missing token, slow first token, then slow completion. The denominator includes failures. Among levels meeting both the sample minimum (default 100) and good fraction (default 0.99), select the highest good requests per measurement second, breaking ties toward less concurrency. Exit 0 returns a choice, 2 means no qualifying level, 1 indicates invalid run data or thresholds. Partial sweeps and mismatched counts are rejected.

The smoke thresholds illustrate the command. Choose limits and sample sizes for your workload. This is an observed point on one curve, with no extrapolation or statistical guarantee.

## Size a mixed fleet

After the sweep above, run `inferops fleet --plan bench/fleet.json`. Edit the example to add pools, each with a benchmark path relative to the plan, a replica limit and a price in cents per hour. The planner checks the model, request shape and timeout, discounts per-replica goodput by utilization and optionally subtracts the largest replica for one failure. It finds the cheapest feasible mix under budget, preferring fewer replicas then higher protected capacity. Exit 2 reports the best affordable mix and remaining gap without recommending it.

This is an offline estimate assuming independent replicas and linear scaling. Validate placement, shared bottlenecks and failover with a real load test. At most 8 pools and 100,000 combinations are accepted. No cluster access or provisioning occurs.

## Design decisions

- [ADR 0001](docs/adr/0001-single-node-k3s-with-the-nvidia-device-plugin.md): single-node k3s
  with the NVIDIA device plugin
- [ADR 0002](docs/adr/0002-vllm-as-the-first-engine.md): vLLM as the first engine, with a
  pinned image
- [ADR 0003](docs/adr/0003-own-load-generator-cross-checked-with-guidellm.md): an in-repo load
  generator, cross-checked with GuideLLM

## Roadmap

| Milestone | Goal | Status |
| --- | --- | --- |
| M1 | Inference baseline: one model, one GPU, honest curves | in progress |
| M2 | Gateway and smart routing across replicas | planned |
| M4 | Observability and failure drills | planned |
| M3 | Scheduling and GPU sharing, with a simulated cluster | planned |

Details: [docs/roadmap.md](docs/roadmap.md).

## Repository layout

```text
src/inferops/bench/   load generator, metrics, report
src/inferops/mock/    mock OpenAI-compatible server
bench/scenarios/      benchmark definitions (YAML)
deploy/vllm/          Kubernetes manifests
docs/                 metric definitions, roadmap, decision records
tests/                everything runs against the mock server
```

## Development

```bash
make test      # no GPU, no network
make lint
make help      # every target
```

## License

MIT
