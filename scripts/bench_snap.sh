#!/usr/bin/env bash
# scripts/bench.sh for Tablao, run against a snapshot of the sources (see snaprun.py).
#
#   scripts/bench_snap.sh SNAPSHOT_SRC SPEC_DIR OUT_DIR [MINUTES] [JOBS]
#
# Each spec runs for MINUTES (default 30) with seed 1 and asks for 10,000 samples; whatever
# it produced by then is measured with scripts/diversity.py. Results go to OUT_DIR/bench.jsonl.
set -u
export SNAP=${1:?snapshot src} SPECS=${2:?spec dir} OUT=${3:?out dir} MINUTES=${4:-30}
JOBS=${5:-2}
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export ROOT

run_one() {
  spec=$1
  name=$(basename "$spec" .fan)
  dir="$OUT/tablao/$name"
  rm -rf "$dir" "$dir.log" && mkdir -p "$(dirname "$dir")"
  start=$(date +%s)
  PYTHONHASHSEED=1 timeout "$((MINUTES * 60))" "$ROOT/.venv/bin/python" "$ROOT/scripts/snaprun.py" "$SNAP" \
    fandango fuzz -f "$spec" --algorithm tablao -n 10000 --max-generations 1000000 \
    --random-seed 1 --progress-bar off --format pickle --directory "$dir" \
    > "$dir.log" 2>&1
  status=$?
  seconds=$(( $(date +%s) - start ))
  mkdir -p "$dir"
  metrics=$("$ROOT/.venv/bin/python" "$ROOT/scripts/snaprun.py" "$SNAP" "$ROOT/scripts/diversity.py" "$spec" "$dir" 2>/dev/null | tail -1)
  [ -n "$metrics" ] || metrics='{}'
  echo "{\"algorithm\": \"tablao\", \"spec\": \"$name\", \"exit\": $status, \"seconds\": $seconds, \"metrics\": $metrics}" >> "$OUT/bench.jsonl"
}
export -f run_one

mkdir -p "$OUT"
for spec in "$SPECS"/*.fan; do echo "$spec"; done | xargs -P "$JOBS" -L 1 bash -c 'run_one "$@"' _
