#!/usr/bin/env bash
# Bring up a complete local stack (Redis, API, arq workers, a local media server), run the load scenarios, tear it down.
# Usage: loadtest/run_local.sh [OUT_DIR]
#   env: WORKERS (default 2)  RATES jobs/s per step (default 0.25,0.5,0.75,1)  STEP seconds per step (default 90)
#        CLIP_SECONDS (default 120)  RATE_MBPS per-download speed of the media server (default 6; 0 = unthrottled)
# With the defaults each job downloads a 2-minute clip in about 13 s, like a real site would, so worker slots fill up.
# Needs redis-server, ffmpeg and the package installed (pip install -e .). Nothing leaves this machine.
#
# The API refuses private addresses (loopback included) whatever the settings, so the media server must listen on an
# address that looks public. In a throwaway container or VM, add one to the loopback interface first (as root):
#     ip addr add 11.0.0.1/32 dev lo
# This machine then reaches its own media server at 11.0.0.1. The real 11.0.0.1 becomes unreachable from it, so never
# do this on a machine that needs it. The SSRF guards stay fully on during the test.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${1:-loadtest/results}
WORKERS=${WORKERS:-2}
RATES=${RATES:-0.25,0.5,0.75,1}
STEP=${STEP:-90}
CLIP_SECONDS=${CLIP_SECONDS:-120}
RATE_MBPS=${RATE_MBPS:-6}
MEDIA_IP=${MEDIA_IP:-11.0.0.1}
if ! python -c "import socket,sys; s=socket.socket(); s.bind((sys.argv[1], 0))" "$MEDIA_IP" 2>/dev/null; then
  echo "No local address $MEDIA_IP: run 'ip addr add $MEDIA_IP/32 dev lo' first (see the comment at the top)" >&2; exit 2
fi
WORK=$(mktemp -d)
mkdir -p "$OUT"
PIDS=()
cleanup() { kill "${PIDS[@]}" 2>/dev/null || true; wait 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT

echo "== media: a ${CLIP_SECONDS} s 360p clip, served at ${RATE_MBPS} Mbit/s per download"
mkdir -p "$WORK/media"
ffmpeg -loglevel error -f lavfi -i "testsrc2=d=$CLIP_SECONDS:s=640x360:r=30" -f lavfi -i "sine=d=$CLIP_SECONDS" -shortest \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p -c:a aac "$WORK/media/clip.mp4"
python loadtest/media_server.py --dir "$WORK/media" --bind "$MEDIA_IP" --port 9200 --rate-mbps "$RATE_MBPS" >"$WORK/media.log" 2>&1 & PIDS+=($!)

redis-server --port 6390 --save "" --appendonly no >"$WORK/redis.log" 2>&1 & PIDS+=($!)

export HOTLOAD_REDIS_URL=redis://127.0.0.1:6390/0
export HOTLOAD_DATA_DIR=$WORK/data
export HOTLOAD_TRUST_PROXY_HEADERS=true          # each virtual user brings its own X-Forwarded-For address
export HOTLOAD_TRUSTED_PROXY_HOPS=1
export HOTLOAD_CANARY_ENABLED=false
export HOTLOAD_SECRET_KEY=loadtest
mkdir -p "$HOTLOAD_DATA_DIR"

# One API process, as the Dockerfile runs it. Workers as configured (4 job slots each).
uvicorn hotload.api.app:app --host 127.0.0.1 --port 8100 --log-level warning >"$WORK/api.log" 2>&1 & PIDS+=($!)
for i in $(seq "$WORKERS"); do arq hotload.worker.WorkerSettings >"$WORK/worker$i.log" 2>&1 & PIDS+=($!); done
for _ in $(seq 60); do curl -sf http://127.0.0.1:8100/healthz >/dev/null && break; sleep 0.5; done

BASE=http://127.0.0.1:8100
MEDIA=http://$MEDIA_IP:9200/clip.mp4
echo "== api (cheap reads)";  python loadtest/loadtest.py --base $BASE --scenario api --users 50 --duration 30 --out "$OUT/api.json" >/dev/null
echo "== extract (burst)";    python loadtest/loadtest.py --base $BASE --media $MEDIA --scenario extract --users 100 --out "$OUT/extract.json" >/dev/null
echo "== jobs (rates $RATES, $WORKERS workers)"
python loadtest/loadtest.py --base $BASE --media $MEDIA --scenario jobs --rates "$RATES" --step "$STEP" --out "$OUT/jobs.json" >/dev/null
curl -s $BASE/metrics >"$OUT/metrics.txt"
mkdir -p "$OUT/logs" && cp "$WORK"/*.log "$OUT/logs/"
grep -h -iE "error|traceback" "$WORK"/api.log "$WORK"/worker*.log | sort | uniq -c | sort -rn | head -20 >"$OUT/log-errors.txt" || true
echo "== results in $OUT"
