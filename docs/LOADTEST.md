# Load test results

First load test, 2026-12-11. The harness is in `loadtest/` (see its README). It ran on one 4-core, 15 GB machine, with the
whole stack local:
- Redis;
- one API process, as the Dockerfile runs it;
- arq workers, with 4 job slots each;
- SQLite and local storage;
- a media server sending a 2-minute 360p clip (12 MB) at 6 Mbit/s per download, so each job holds its worker slot for
  about 16 s, as a real download would.

Every virtual user had its own client IP, so the real per-IP rate limits applied. The SSRF guards stayed fully on.

## Results

**Cheap reads** (50 concurrent users, 30 s): about **920 requests/s** from one API process, all answered.
`GET /api/v1/jobs/{id}` p50 69 ms, p99 137 ms. `GET /api/v1/status` p99 133 ms.

**Job pipeline**: submit, poll once a second, download the file. Two runs:

| Workers (slots) | Arrivals | Completed | Queue wait p50 / p95 | End to end p50 / p95 | Largest backlog |
|---|---|---|---|---|---|
| 2 (8) | 0.25/s | 22/22 | 1 s / 1 s | 17 s / 18 s | 1 |
| 2 (8) | 0.5/s | 45/45 | 3 s / 7 s | 19 s / 24 s | 4 |
| 2 (8) | 0.75/s | 67/67 | 24 s / 45 s | 40 s / 62 s | 24, drained in 66 s |
| 2 (8) | 1/s | 90/90 | 46 s / 91 s | 62 s / 107 s | 47, drained in 116 s |
| 4 (16) | 0.75/s | 67/67 | 1 s / 1 s | 17 s / 19 s | 1 |
| 4 (16) | 1/s | 90/90 | 3 s / 6 s | 20 s / 23 s | 7, drained in 23 s |

Queue waits are measured by polling once a second, so 1 s means "picked up at once".

- **Throughput is set by job slots and job length, and nothing else showed strain.** 8 slots completed about 26 jobs a
  minute (0.44/s) and 16 slots about 48 a minute, which is `slots / seconds per job`. Above that rate the backlog grew
  steadily for as long as arrivals continued, and then drained. No job failed and none was lost.
- **The API was unaffected by saturated workers.** Status polls stayed under 25 ms at p99 while 47 jobs waited.
- **The queue metrics behaved as the alerts expect.** `hotload_queue_oldest_seconds` climbed steadily during overload
  (to 93 s) and returned to 0 when the backlog cleared. `hotload_jobs_running` stayed pinned at the slot count.

**Metadata burst** (100 simultaneous `POST /api/v1/extract`): 66 to 88 answered, the rest refused at once with 503 ("busy,
try again"). That refusal is the designed load shedding: 8 extractions run at a time and a request waits at most 5 s for
a slot.

## Bugs it found (both fixed, with regression tests)

1. **Concurrent first start on SQLite crashed.** The API and the workers start together and all run migrations. On a new
   SQLite database, 4 of 5 simultaneous processes crashed (`table alembic_version already exists`). This is what
   `docker compose up` does on a first self-host install. The earlier fix only covered PostgreSQL. SQLite migrations now
   hold a file lock (`migrations/__init__.py`).
2. **A burst of requests could fail with "database is locked".** When the blocklist cache expired, every request in
   flight re-read it from the database: 100 reads at once. On SQLite each read waits for the write lock (see below), and
   3 to 4 of the 100 waited past the 5 s limit and got a 500. The cache now refreshes once while the others wait for it,
   and an admin change made during a refresh is not lost (`api/admin.py`). Re-run twice: zero lock errors.

## Sizing

```
workers per queue = ceil(peak jobs per second x average seconds per job / 4) + 1 spare
```

Measure the average job length on your production traffic: `hotload_job_seconds_sum / hotload_job_seconds_count`.
Real jobs are mostly network time (site speed, proxies), not CPU. Re-run this test on staging with your own `RATE_MBPS`.

## What this test does not show (honest list)

- **The client and the stack shared 4 cores.** The API, worker and Redis numbers are lower bounds, not limits.
- **Production differences were not tested:** no real sites, proxies or bandwidth limits; no PostgreSQL or S3; no
  hardened containers or egress proxy; no SSE clients. Server-sent events hold a connection and read Redis once a second
  per open job.
- **Only anonymous users were simulated.** Signed-in requests look up the user in the database on every request.
- **On SQLite, every transaction takes the write lock** (`BEGIN IMMEDIATE`, chosen so that two plan changes cannot
  overwrite each other). Reads from the API and the workers therefore queue behind one another. Fixing the cache stampede
  removed the burst that exposed this. Heavy signed-in traffic on SQLite could still meet it. The hosted service must use
  PostgreSQL. Self-hosters with many accounts should too.
- **Not run:** a long soak test for memory growth, and a run against the full hardened stack.
