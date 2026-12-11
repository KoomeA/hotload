# Load testing

- `loadtest.py`: the client. Three scenarios: `api` (cheap reads), `jobs` (the full pipeline at stepped arrival rates)
  and `extract` (a burst of metadata fetches). It only needs `httpx`, and it can point at any deployment.
- `media_server.py`: a static file server that sends each response at a fixed rate. A test job then holds its worker
  slot for as long as a real download would.
- `run_local.sh`: starts Redis, the API (one process, as in the Dockerfile), the arq workers and the media server on
  this machine, runs all three scenarios and stops everything. Nothing leaves the machine.

Results of the first run, and what they mean for sizing: [docs/LOADTEST.md](../docs/LOADTEST.md).

## Run it locally

```bash
ip addr add 11.0.0.1/32 dev lo     # once, as root, in a throwaway container or VM (see run_local.sh for why)
pip install -e .
loadtest/run_local.sh loadtest/results
```

Tune it with these environment variables:
- `WORKERS`: worker processes, 4 job slots each.
- `RATES`: jobs per second, one step each.
- `STEP`: seconds per step.
- `CLIP_SECONDS`: length of the test clip.
- `RATE_MBPS`: download speed per job.

Results land as JSON in the output folder, with the final `/metrics` and a count of error lines from the logs.

## Against staging

1. Run the API with `HOTLOAD_TRUST_PROXY_HEADERS=true` and `HOTLOAD_TRUSTED_PROXY_HOPS=1`. Every virtual user sends
   its own `X-Forwarded-For` address, so the per-IP rate limits apply per user. Do this only on staging that the test
   client alone can reach: with that setting, anyone could choose their own IP.
2. Host a test file on a server you control, and give its URL as `--media`. **Never load-test against third-party
   sites:** it is abuse, and it gets your egress IPs blocked.
3. Run the scenarios:

```bash
python loadtest/loadtest.py --base https://staging.example --scenario api --users 50 --duration 60
python loadtest/loadtest.py --base https://staging.example --media https://files.example/clip.mp4 \
    --scenario jobs --rates 0.25,0.5,1 --step 120 --metrics-token "$HOTLOAD_METRICS_TOKEN" --out jobs.json
```

## Reading the `jobs` results

Per step:
- `queue_wait_s`: time from submit until a worker took the job. The client polls once a second, so 1 s is the floor.
- `end_to_end_s`: time from submit until the file is ready.
- `queue_waiting_max`: the largest backlog seen on `/metrics`.

Capacity is the highest rate whose backlog drains as fast as it builds. Above it, `queue_waiting_max` and the waits
keep growing for as long as arrivals continue, and `drain_seconds_after_arrivals` gets long.
