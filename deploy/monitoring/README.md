# Monitoring

- `alerts.yml`: Prometheus alerting rules for every metric-based alert in docs/LAUNCH.md section 4.
- `alerts.test.yml`: their unit tests. Run `promtool test rules alerts.test.yml` from this folder (CI does).
- `prometheus.yml`: an example scrape configuration.

## What Hotload exports
`GET /metrics` (Prometheus text). With `HOTLOAD_METRICS_TOKEN` set it needs `Authorization: Bearer <token>`. In hosted
mode it stays off until a token is set.

| Metric | Type | Meaning |
|---|---|---|
| `hotload_queue_depth{queue}` | gauge | jobs due and waiting for a worker (`default`, `priority`); running and deferred jobs excluded |
| `hotload_queue_oldest_seconds{queue}` | gauge | how long the oldest waiting job has waited (0 when none wait) |
| `hotload_jobs_running` | gauge | jobs a worker is running now, all queues |
| `hotload_scheduled_running` | gauge | scheduled live recordings running now |
| `hotload_schedules_waiting` | gauge | scheduled recordings waiting for their stream |
| `hotload_payments_attention{status}` | gauge | `held` (money received, not granted) and `disputed` payments |
| `hotload_reports_open{kind}` | gauge | open abuse reports: `copyright`, `abuse`, `csam`, `other` |
| `hotload_reports_oldest_open_seconds{kind}` | gauge | how long the oldest open report of each kind has waited |
| `hotload_db_up` | gauge | 1 when this replica could query the database within 5 s for this scrape |
| `hotload_http_responses_total{class}` | counter | API responses by status class (`2xx`, `4xx`, `5xx`, ...) |
| `hotload_jobs_total{state,preset,adult}`, `hotload_job_errors_total`, `hotload_job_seconds_*` | counter | finished jobs |
| `hotload_extract_total`, `hotload_webhooks_total{result}`, `hotload_scheduled_total{result}` | counter | metadata fetches, webhook deliveries, schedules |
| `hotload_canary_up{name,site}`, `hotload_canary_seconds`, `hotload_canary_last_run_timestamp` | gauge | site canaries |

The gauges are computed when `/metrics` is scraped, so they are always current. Counters live in Redis and are shared by
every process. **Every API replica reports the same values**, so aggregate with `max()` across replicas, never `sum()`.
The exception is `hotload_db_up`, which is each replica's own connection: alert on it per replica. The rules already do this.

A worker that is killed outright (OOM, SIGKILL) leaves arq's in-progress markers behind until they expire (job timeout
+ 10 s, about 90 minutes). Until then its jobs count as running and are not counted as waiting. `HotloadWorkersNotWorking`
can be delayed by that much. The backlog alerts still fire for the jobs queued behind them.

## Alerts that are not metrics
These remain log alerts. Match them in your log pipeline on the JSON `msg` field at level `ERROR`:
- `payment amount mismatch`: a provider confirmed a different amount or currency than was asked; nothing was granted.
- `dispute RESOLVED by provider`: confirm the outcome (won, or chargeback) in the admin console.
- `payment completed` with `paid_after_close=true`: a late payment was granted; check that the customer got it.

## Severity
`page` means a person must act now: the service is down, money is disputed, or a CSAM report is open. `ticket` means this
working day. Route them in Alertmanager by the `severity` label.
