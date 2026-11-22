#!/usr/bin/env bash
# 10,000 pickled samples per (algorithm, spec, max-nodes, restart).
#
#   scripts/campaign.sh SPEC_DIR OUT_DIR [JOBS]
#
# restart=1000: ten independent runs of 1,000 samples (batch_0 .. batch_9).
# restart=none: one run of 10,000 samples (batch_0).
# ALGS=simple runs one generator only. Each run gets its own seed, so every batch is reproducible on its own.
set -u
SPECS=${1:?spec dir}
OUT=${2:?out dir}
JOBS=${3:-10}
FANDANGO=${FANDANGO:-"$(dirname "$0")/../.venv/bin/fandango"}
TIMEOUT=${TIMEOUT:-86400}

jobs_list() {
  for alg in ${ALGS:-simple tablao}; do
    for spec in "$SPECS"/*.fan; do
      for maxnodes in 200 1000; do
        for restart in 1000 none; do
          if [ "$restart" = none ]; then batches=1; n=10000; else batches=10; n=1000; fi
          for ((b = 0; b < batches; b++)); do
            echo "$alg $spec $maxnodes $restart $b $n"
          done
        done
      done
    done
  done
}

run_one() {
  alg=$1 spec=$2 maxnodes=$3 restart=$4 b=$5 n=$6
  name=$(basename "$spec" .fan)
  dir="$OUT/$alg/$name/nodes$maxnodes/restart$restart/batch_$b"
  [ -f "$dir/DONE" ] && return 0
  # Fandango wants an empty output directory, so the log sits beside it.
  rm -rf "$dir" "$dir.log" && mkdir -p "$dir"
  seed=$((1000 + b))
  start=$(date +%s)
  PYTHONHASHSEED=$seed timeout "$TIMEOUT" "$FANDANGO" fuzz \
    -f "$spec" \
    --algorithm "$alg" \
    --max-nodes "$maxnodes" \
    -n "$n" \
    --max-generations 1000000 \
    --random-seed "$seed" \
    --progress-bar off \
    --format pickle \
    --directory "$dir" \
    > "$dir.log" 2>&1
  status=$?
  count=$(find "$dir" -name '*.pickle' | wc -l | tr -d ' ')
  echo "$alg,$name,$maxnodes,$restart,$b,$status,$count,$(( $(date +%s) - start ))" >> "$OUT/runs.csv"
  # Fandango exits 0 after some errors: a run counts only with all its samples.
  [ "$status" = 0 ] && [ "$count" = "$n" ] && touch "$dir/DONE"
}
export -f run_one
export OUT FANDANGO TIMEOUT

mkdir -p "$OUT"
[ -f "$OUT/runs.csv" ] || echo "algorithm,spec,max_nodes,restart,batch,exit,samples,seconds" > "$OUT/runs.csv"
jobs_list | xargs -P "$JOBS" -L 1 bash -c 'run_one "$@"' _
