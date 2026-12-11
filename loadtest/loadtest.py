"""Load test for a Hotload deployment. Only needs httpx (already a Hotload dependency).

Scenarios
  api      closed loop: C virtual users repeatedly hit cheap read endpoints (status, presets, job status).
  jobs     open loop: jobs arrive at fixed rates (--rates, jobs/second, each held for --step seconds). Every job is
           submitted, polled once a second like the web UI does, and its file downloaded. Shows where the queue starts
           to grow without bound: that is the worker capacity.
  extract  a burst of concurrent metadata fetches: shows the bounded extraction pool shedding load with 503.

Each virtual user sends its own X-Forwarded-For address (198.18.0.0/15, the benchmarking range), so the per-IP rate
limits apply per user as they would in production. The API must run with HOTLOAD_TRUST_PROXY_HEADERS=true and
HOTLOAD_TRUSTED_PROXY_HOPS=1 for that, and only where the test client is the only one that can reach it.

Point --media at something you are allowed to fetch at volume (loadtest/run_local.sh serves local test files).
Never load-test against third-party sites.

    python loadtest/loadtest.py --base http://127.0.0.1:8000 --media http://11.0.0.1:9200/clip.mp4 \\
        --scenario jobs --rates 0.5,1,2 --step 60 --out results.json
"""

import argparse
import asyncio
import ipaddress
import itertools
import json
import random
import time
from collections import Counter

import httpx

_ips = (str(ipaddress.ip_address("198.18.0.0") + i) for i in itertools.count(1))


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return round(values[lo] + (values[hi] - values[lo]) * (k - lo), 4)


def summary(latencies: list[float]) -> dict:
    return {"n": len(latencies), "p50": pct(latencies, 0.5), "p95": pct(latencies, 0.95), "p99": pct(latencies, 0.99),
            "max": round(max(latencies), 4) if latencies else None}


class Recorder:
    def __init__(self):
        self.lat: dict[str, list[float]] = {}
        self.codes: dict[str, Counter] = {}

    async def call(self, client: httpx.AsyncClient, name: str, method: str, url: str, **kw) -> httpx.Response | None:
        started = time.perf_counter()
        try:
            r = await client.request(method, url, **kw)
            code = str(r.status_code)
        except httpx.HTTPError as exc:
            r, code = None, type(exc).__name__
        self.lat.setdefault(name, []).append(time.perf_counter() - started)
        self.codes.setdefault(name, Counter())[code] += 1
        return r

    def report(self) -> dict:
        return {name: {**summary(v), "codes": dict(self.codes[name])} for name, v in sorted(self.lat.items())}


async def scrape(client: httpx.AsyncClient, base: str, token: str | None) -> dict[str, float]:
    headers = {"authorization": f"Bearer {token}"} if token else {}
    try:
        text = (await client.get(f"{base}/metrics", headers=headers)).text
    except httpx.HTTPError:
        return {}
    out = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and " " in line:
            name, value = line.rsplit(" ", 1)
            try:
                out[name] = float(value)
            except ValueError:
                pass
    return out


async def sample_metrics(base: str, token: str | None, samples: list, stop: asyncio.Event, every: float = 2.0):
    async with httpx.AsyncClient(timeout=10) as client:
        t0 = time.monotonic()
        while not stop.is_set():
            m = await scrape(client, base, token)
            samples.append({"t": round(time.monotonic() - t0, 1),
                            "waiting": m.get('hotload_queue_depth{queue="default"}'),
                            "oldest_wait": m.get('hotload_queue_oldest_seconds{queue="default"}'),
                            "running": m.get("hotload_jobs_running")})
            try:
                await asyncio.wait_for(stop.wait(), every)
            except TimeoutError:
                pass


# --- scenario: cheap reads ------------------------------------------------------------------------------------------

async def scenario_api(args) -> dict:
    rec = Recorder()
    deadline = time.monotonic() + args.duration

    async def user():
        async with httpx.AsyncClient(base_url=args.base, timeout=30, headers={"x-forwarded-for": next(_ips)}) as c:
            while time.monotonic() < deadline:
                await rec.call(c, "GET /api/v1/status", "GET", "/api/v1/status")
                await rec.call(c, "GET /api/v1/presets", "GET", "/api/v1/presets")
                await rec.call(c, "GET /api/v1/jobs/{unknown}", "GET", f"/api/v1/jobs/{random.getrandbits(48):x}")

    started = time.monotonic()
    await asyncio.gather(*(user() for _ in range(args.users)))
    elapsed = time.monotonic() - started
    total = sum(len(v) for v in rec.lat.values())
    return {"users": args.users, "seconds": round(elapsed, 1), "requests": total, "rps": round(total / elapsed, 1),
            "endpoints": rec.report()}


# --- scenario: the job pipeline --------------------------------------------------------------------------------------

async def one_job(args, rec: Recorder, outcomes: list) -> None:
    preset = random.choices(args.presets, weights=args.weights)[0]
    out = {"preset": preset, "state": "submit-failed"}
    t0 = time.monotonic()
    async with httpx.AsyncClient(base_url=args.base, timeout=60, headers={"x-forwarded-for": next(_ips)}) as c:
        r = await rec.call(c, "POST /api/v1/jobs", "POST", "/api/v1/jobs", json={"url": args.media, "preset": preset})
        if r is None or r.status_code != 202:
            out["detail"] = r.status_code if r is not None else "no response"
            outcomes.append(out)
            return
        job = r.json()
        started_at = None
        while time.monotonic() - t0 < args.job_timeout:
            await asyncio.sleep(1.0)  # the web UI's SSE stream also checks once a second
            r = await rec.call(c, "GET /api/v1/jobs/{id}", "GET", f"/api/v1/jobs/{job['id']}")
            if r is None or r.status_code != 200:
                continue
            job = r.json()
            if job["state"] != "queued" and started_at is None:
                started_at = time.monotonic()
            if job["state"] in ("done", "error"):
                break
        out["state"] = job["state"] if job["state"] in ("done", "error") else "timeout"
        out["wait"] = round((started_at or time.monotonic()) - t0, 2)  # submit -> a worker picked it up (1 s resolution)
        if job["state"] == "error":
            out["detail"] = job.get("message")
        if job["state"] == "done" and job.get("download_url"):
            size = 0
            dl_start = time.perf_counter()
            try:
                async with c.stream("GET", job["download_url"]) as resp:
                    async for chunk in resp.aiter_bytes(1 << 16):
                        size += len(chunk)
                    code = str(resp.status_code)
            except httpx.HTTPError as exc:
                code = type(exc).__name__
            rec.lat.setdefault("GET /api/v1/jobs/{id}/file", []).append(time.perf_counter() - dl_start)
            rec.codes.setdefault("GET /api/v1/jobs/{id}/file", Counter())[code] += 1
            out["bytes"] = size
            if code != "200" or not size:
                out["state"] = "download-failed"
        out["total"] = round(time.monotonic() - t0, 2)
    outcomes.append(out)


def job_stats(outcomes: list, seconds: float) -> dict:
    done = [o for o in outcomes if o["state"] == "done"]
    return {
        "submitted": len(outcomes),
        "outcomes": dict(Counter(o["state"] for o in outcomes)),
        "completed_per_minute": round(60 * len(done) / seconds, 1),
        "queue_wait_s": summary([o["wait"] for o in done]),
        "end_to_end_s": summary([o["total"] for o in done]),
        "by_preset_end_to_end_s": {p: summary([o["total"] for o in done if o["preset"] == p])
                                   for p in sorted({o["preset"] for o in done})},
        "errors": dict(Counter(str(o.get("detail")) for o in outcomes if o["state"] != "done").most_common(5)),
    }


async def scenario_jobs(args) -> dict:
    steps = []
    for rate in args.rates:
        rec, outcomes, samples, stop = Recorder(), [], [], asyncio.Event()
        sampler = asyncio.create_task(sample_metrics(args.base, args.metrics_token, samples, stop))
        tasks = []
        t0 = time.monotonic()
        n = int(rate * args.step)
        for i in range(n):  # evenly spaced arrivals with a little jitter (open loop: arrivals do not wait for results)
            target = t0 + i / rate + random.uniform(0, 0.2 / rate)
            await asyncio.sleep(max(0.0, target - time.monotonic()))
            tasks.append(asyncio.create_task(one_job(args, rec, outcomes)))
        arrivals_done = time.monotonic()
        await asyncio.gather(*tasks)
        drained = time.monotonic()
        stop.set()
        await sampler
        waits = [s["waiting"] for s in samples if s["waiting"] is not None]
        step = {"rate_per_s": rate, "arrival_seconds": round(arrivals_done - t0, 1),
                "drain_seconds_after_arrivals": round(drained - arrivals_done, 1),
                **job_stats(outcomes, drained - t0),
                "queue_waiting_max": max(waits) if waits else None,
                "queue_waiting_at_end_of_arrivals": next((s["waiting"] for s in reversed(samples)
                                                          if s["t"] <= arrivals_done - t0), None),
                "endpoints": rec.report(), "queue_samples": samples}
        steps.append(step)
        print(f"rate {rate}/s: {step['outcomes']}  wait p95 {step['queue_wait_s']['p95']}s  "
              f"e2e p95 {step['end_to_end_s']['p95']}s  max waiting {step['queue_waiting_max']}", flush=True)
        await asyncio.sleep(args.cooldown)
    return {"steps": steps}


# --- scenario: metadata burst ----------------------------------------------------------------------------------------

async def scenario_extract(args) -> dict:
    rec = Recorder()

    async def one():
        async with httpx.AsyncClient(base_url=args.base, timeout=120, headers={"x-forwarded-for": next(_ips)}) as c:
            await rec.call(c, "POST /api/v1/extract", "POST", "/api/v1/extract", json={"url": args.media})

    started = time.monotonic()
    await asyncio.gather(*(one() for _ in range(args.users)))
    return {"concurrent": args.users, "seconds": round(time.monotonic() - started, 1), "endpoints": rec.report()}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", required=True)
    ap.add_argument("--media", help="media URL the jobs and extractions fetch")
    ap.add_argument("--scenario", choices=["api", "jobs", "extract"], required=True)
    ap.add_argument("--users", type=int, default=50, help="api: concurrent users; extract: concurrent requests")
    ap.add_argument("--duration", type=float, default=30, help="api: seconds")
    ap.add_argument("--rates", default="0.5,1,2", help="jobs: arrival rates in jobs/second, one step each")
    ap.add_argument("--step", type=float, default=60, help="jobs: seconds of arrivals per rate")
    ap.add_argument("--cooldown", type=float, default=10)
    ap.add_argument("--presets", default="best_mp4,mp3", help="jobs: presets to mix")
    ap.add_argument("--weights", default="3,1", help="jobs: relative weight of each preset")
    ap.add_argument("--job-timeout", type=float, default=600)
    ap.add_argument("--metrics-token")
    ap.add_argument("--out", help="write the full results as JSON")
    args = ap.parse_args()
    args.rates = [float(r) for r in args.rates.split(",")]
    args.presets = args.presets.split(",")
    args.weights = [float(w) for w in args.weights.split(",")]
    if args.scenario in ("jobs", "extract") and not args.media:
        ap.error("--media is required for this scenario")

    result = asyncio.run({"api": scenario_api, "jobs": scenario_jobs, "extract": scenario_extract}[args.scenario](args))
    result = {"scenario": args.scenario, "base": args.base, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              **result}
    text = json.dumps(result, indent=2)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    summary_view = {k: v for k, v in result.items() if k != "steps"}
    if "steps" in result:
        summary_view["steps"] = [{k: v for k, v in s.items() if k != "queue_samples"} for s in result["steps"]]
    print(json.dumps(summary_view, indent=2))


if __name__ == "__main__":
    main()
