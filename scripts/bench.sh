#!/usr/bin/env bash
# Equal-time comparison of generators on every spec.
#
#   scripts/bench.sh SPEC_DIR OUT_DIR [MINUTES] [JOBS]
#
# Each (algorithm, spec) runs for MINUTES (default 30) with seed 1 and asks for 10,000
# samples; whatever it produced by then is measured with scripts/diversity.py. Results go to
# OUT_DIR/bench.jsonl, one line per run. ALGS (default "tablao simple") picks the generators.
# Keep JOBS low on a shared machine: one Tablao run can hold several GB.
set -u
SPECS=${1:?spec dir}
OUT=${2:?out dir}
MINUTES=${3:-30}
JOBS=${4:-2}
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export SPECS OUT MINUTES ROOT

run_one() {
  alg=$1 spec=$2
  name=$(basename "$spec" .fan)
  dir="$OUT/$alg/$name"
  rm -rf "$dir" "$dir.log" && mkdir -p "$(dirname "$dir")"
  start=$(date +%s)
  PYTHONHASHSEED=1 timeout "$((MINUTES * 60))" "$ROOT/.venv/bin/fandango" fuzz \
    -f "$spec" --algorithm "$alg" -n 10000 --max-generations 1000000 \
    --random-seed 1 --progress-bar off --format pickle --directory "$dir" \
    > "$dir.log" 2>&1
  status=$?
  seconds=$(( $(date +%s) - start ))
  mkdir -p "$dir"
  metrics=$("$ROOT/.venv/bin/python" "$ROOT/scripts/diversity.py" "$spec" "$dir" 2>/dev/null | tail -1)
  [ -n "$metrics" ] || metrics='{}'
  echo "{\"algorithm\": \"$alg\", \"spec\": \"$name\", \"exit\": $status, \"seconds\": $seconds, \"metrics\": $metrics}" >> "$OUT/bench.jsonl"
}
export -f run_one

mkdir -p "$OUT"
for spec in "$SPECS"/*.fan; do
  for alg in ${ALGS:-tablao simple}; do
    echo "$alg $spec"
  done
done | xargs -P "$JOBS" -L 1 bash -c 'run_one "$@"' _
