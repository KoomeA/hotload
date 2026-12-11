"""Redis-backed metrics shared by the API and worker processes, rendered as Prometheus text.

The API and worker are separate processes, so counters live in one Redis hash instead of in-process
registries; `/metrics` renders them on demand. No client library is required.
"""

import re
from collections.abc import Mapping

from redis.asyncio import Redis

KEY = "hotload:metrics"
_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")


def _field(name: str, labels: Mapping[str, str]) -> str:
    assert _NAME.fullmatch(name), name
    lab = ",".join(f'{k}="{_escape(str(v))}"' for k, v in sorted(labels.items()))
    return f"{name}{{{lab}}}" if lab else name


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:80]


async def inc(redis: Redis, name: str, amount: float = 1, /, **labels: str) -> None:
    await redis.hincrbyfloat(KEY, _field(name, labels), amount)


async def observe(redis: Redis, name: str, value: float, /, **labels: str) -> None:
    """Record a summary observation as `<name>_sum` and `<name>_count`."""
    await redis.hincrbyfloat(KEY, _field(f"{name}_sum", labels), value)
    await redis.hincrbyfloat(KEY, _field(f"{name}_count", labels), 1)


async def set_gauge(redis: Redis, name: str, value: float, /, **labels: str) -> None:
    await redis.hset(f"{KEY}:gauges", _field(name, labels), value)


async def render(redis: Redis) -> str:
    lines: list[str] = []
    for key in (KEY, f"{KEY}:gauges"):
        data = await redis.hgetall(key)
        for field_name in sorted(data):
            lines.append(f"{field_name} {float(data[field_name]):.15g}")
    return "\n".join(lines) + "\n"


# --- live gauges, computed when /metrics is scraped (always current; nothing to keep in step)

ARQ_IN_PROGRESS = "arq:in-progress:"
_SCAN_CAP = 10_000  # a queue longer than this is reported as at least this long: the alert has long fired by then


async def queue_lines(redis: Redis, queues: Mapping[str, str], now: float) -> list[str]:
    """Jobs waiting in each arq queue and how long the oldest has waited. arq keeps a running job in its queue's sorted set
    until it finishes, so jobs with an in-progress marker are counted as running, not waiting. Deferred jobs (retries,
    webhook backoff) are not due yet and are not counted."""
    lines: list[str] = []
    running = 0
    now_ms = now * 1000
    for key, label in queues.items():
        due = await redis.zrangebyscore(key, "-inf", now_ms, start=0, num=_SCAN_CAP, withscores=True)
        flags = []
        if due:
            async with redis.pipeline(transaction=False) as pipe:
                for job_id, _ in due:
                    pipe.exists(ARQ_IN_PROGRESS + job_id)
                flags = await pipe.execute()
        waiting = [score for (_, score), busy in zip(due, flags, strict=True) if not busy]
        running += len(due) - len(waiting)
        oldest = max(0.0, (now_ms - min(waiting)) / 1000) if waiting else 0.0
        lines.append(f'{_field("hotload_queue_depth", {"queue": label})} {len(waiting)}')
        lines.append(f'{_field("hotload_queue_oldest_seconds", {"queue": label})} {oldest:.15g}')
    lines.append(f"hotload_jobs_running {running}")
    return lines


def gauge_lines(values: Mapping[tuple[str, tuple[tuple[str, str], ...]], float]) -> list[str]:
    """Render {(name, ((label, value), ...)): number} as Prometheus lines."""
    return [f"{_field(name, dict(labels))} {float(v):.15g}" for (name, labels), v in sorted(values.items())]
