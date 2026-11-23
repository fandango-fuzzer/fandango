#!/usr/bin/env bash
# Keep the summed resident memory of Fandango processes under a limit.
#
#   scripts/memguard.sh [LIMIT_GB]
#
# Every 5 s, while the total exceeds LIMIT_GB (default 9), the largest Fandango process is
# killed and logged to stderr. Stop the guard with Ctrl-C or kill.
LIMIT_KB=$(( ${1:-9} * 1024 * 1024 ))
while true; do
  total=0; big=0; bigpid=
  while read -r pid rss; do
    total=$(( total + rss ))
    if [ "$rss" -gt "$big" ]; then big=$rss; bigpid=$pid; fi
  done < <(ps -axo pid=,rss=,command= | awk '/[f]andango (fuzz|-m)|ssamp\.py|tprof\.py/ {print $1, $2}')
  if [ "$total" -gt "$LIMIT_KB" ] && [ -n "$bigpid" ]; then
    echo "$(date +%T) total $((total / 1024)) MB over limit, killing $bigpid ($((big / 1024)) MB)" >&2
    kill "$bigpid"
  fi
  sleep 5
done
