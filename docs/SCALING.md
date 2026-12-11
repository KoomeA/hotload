# Scaling and operations

## Components and what scales
| Component | Scale by | State |
|---|---|---|
| API (`uvicorn`) | more replicas behind a load balancer | none (Redis + DB + object store) |
| Workers (`arq`) | more replicas; one pool per queue | none when `HOTLOAD_STORAGE_BACKEND=s3` |
| Redis | one instance (managed Redis recommended) | jobs, queues, rate limits, counters |
| Database | PostgreSQL (`pip install "hotload[postgres]"`) | users, payments, keys, blocklist |
| Files | S3 / R2 / MinIO | short-lived (TTL, default 1 h) |

With **local** storage the API and workers must share one disk (a single host or a shared volume). With **S3/R2** workers
upload the finished file and delete their local copy, downloads are 15-minute signed redirects, and batch ZIPs stream from
the bucket, so replicas can run anywhere.

## Priority queues
When `HOTLOAD_QUOTAS_ENABLED=true`, Premium/Pro jobs are enqueued on `hotload:priority`; everyone else uses the default queue.
Run separate worker pools:
```bash
arq hotload.worker.WorkerSettings                                   # default queue (free + anonymous)
HOTLOAD_WORKER_QUEUE=hotload:priority arq hotload.worker.WorkerSettings   # paying plans
```
Size the priority pool for paying traffic so free-tier bursts never delay it. Webhook deliveries follow the queue of the job
that triggered them. Self-hosters without plans enforced use only the default queue (`worker-priority` is behind the
`hosted` Compose profile).

## Autoscaling
Scale workers on the queue, not CPU: jobs are bursty and mostly wait on the network. Per-process proxy health means each
worker learns about a bad proxy on its own, so keep pools of at least 2-3 workers per queue.

`/metrics` exports what to scale on (deploy/monitoring/README.md):
- `hotload_queue_depth{queue}`: jobs due and waiting for a worker (`default` or `priority`).
- `hotload_queue_oldest_seconds{queue}`: how long the oldest one has waited. This is what users feel.
- `hotload_jobs_running`: busy slots across all workers.

Every API replica reports the same values: use `max()`, never `sum()`.

**Rule.** Each worker runs 4 jobs at once (`max_jobs`), so a pool needs about `ceil((waiting + running) / 4)` workers.
Scale a pool **up** when `hotload_queue_oldest_seconds` passes your target (suggested: 60 s for `priority`, 300 s for
`default`; the alert rules use the same numbers). Scale it **down** only after it has been empty for 15 minutes. A worker
being removed may be holding a live recording for up to `HOTLOAD_MAX_LIVE_MINUTES`, so drain it: arq finishes its running
jobs on SIGTERM, up to the stop grace period. Give it at least the longest recording.

On Kubernetes with KEDA (an example, not run here), the Prometheus scaler expresses the rule directly:

```yaml
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata: { name: hotload-worker-priority }
spec:
  scaleTargetRef: { name: hotload-worker-priority }
  minReplicaCount: 2
  maxReplicaCount: 20
  cooldownPeriod: 900
  triggers:
    - type: prometheus
      metadata:
        serverAddress: http://prometheus:9090
        query: max(hotload_queue_depth{queue="priority"})   # waiting jobs per replica target below
        threshold: "4"
```

With Compose or plain VMs, the alerts (`HotloadQueueBacklog`, `HotloadPriorityQueueBacklog`) are the signal:
`docker compose up -d --scale worker=N`.

## Object storage notes
- Cloudflare R2: endpoint `https://<account-id>.r2.cloudflarestorage.com`, region `auto`, S3 API token with object read/write
  on the bucket. Files expire via the worker's cleanup cron (every 10 minutes); add a bucket lifecycle rule (1 day) as a second layer.
- Keep the bucket **private**. Access is only through short-lived signed URLs minted after the job token is checked.
- Signed URLs are bearer links: anyone holding one can download until it expires (`HOTLOAD_S3_PRESIGN_SECONDS`, default 900).

## Operations checklist
- Migrations run on startup (API and worker). Several processes may start at once: a PostgreSQL advisory lock serialises them.
- Back up the database (users, payments, keys). Redis and the bucket hold only transient data.
- Alerts: load `deploy/monitoring/alerts.yml` into Prometheus (queue backlog, workers down, 5xx rate, canaries, held and
  disputed payments, open reports, disk). The few alerts that remain log-based are listed in deploy/monitoring/README.md.
