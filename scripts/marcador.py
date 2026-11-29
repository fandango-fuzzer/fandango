"""The scorecard of an experiment: versions of the sources run side by side and measured.

    python scripts/marcador.py run NAME --tags base=7026b712:simple old=7026b712 new=WORK
        [--specs php png ...] [--asked 200 1000] [--seeds 1 2 3] [--groups 2] [--side 3]
        [--minutes 30] [--env TABLAO_MEMORY_MB=1800] [--ceiling 2600] [--below 5500] [--keep]
        [--at 30 60 120]
    python scripts/marcador.py table NAME [--stop 200]

`run` asks each version (a tag and where its sources are: a commit, WORK for the working
tree as it is now, or the path of a `src` directory; `:simple` after it for Fandango's own
algorithm instead of Tablao; `%VAR=VALUE` after that, once or more, for environment
variables of this version alone, such as `noguide=4bd26a4d%TABLAO_NO_GUIDE=1`) for `--asked` outputs of each specification with each seed. The versions of one specification, number and seed run at the
same time, so that they share the load of the machine (`--side` of them at a time, in the
order of the tags, where all at once would hold too much memory); `--groups` such sets run
at once. `--env` sets environment variables for every run (the same for all versions),
and `--ceiling` stops a run that holds more than so many megabytes, with its stacks in its
log. With `--below` a set starts only while the Fandango runs of the machine, other
experiments' included, hold less than so many megabytes.
Each run is measured with `cobertura.py` after 200 and 1,000 outputs and at its end, and its
outputs are deleted unless `--keep` is given. With `--at`, it is also measured on the outputs
it had written so many seconds after it started (a row with `at`; `empty` where it had
written none), so that versions can be compared at equal time. One JSON line per run and stop goes to
`../campaign/marcador/NAME/results.jsonl`:

  seconds, first   the run's time and the time to its first output (time the machine was
                   awake; `slept` says how long it was not)
  rss_mb           the most memory the run held
  the measures of `cobertura.py`: nonterminals, alternatives, repetitions, constraints,
  lines, branches, chains, values (covered and total), valid, outputs and shapes (distinct)

`table` prints, per specification, number asked for and stop, the median over the seeds of
each measure for each tag, with the least and the most where they differ, and counts the
measures in which a tag is above or below the first one with every seed.

Each line also says whether the machine was on battery when the run ended (`battery`)
and how long a fixed loop took then (`pace`, see `pace`): runs with a slow pace are not
to be compared for time with the others. No run is started on battery.

A run is not started while base Fandango's PNG run is going (it holds 9 GB, and the memory
guard would stop it) or while no memory guard is running.
"""

import argparse
import collections
import glob
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAMPAIGN = os.path.join(os.path.dirname(ROOT), "campaign")
HOME = os.path.join(CAMPAIGN, "marcador")
MEASURES = ("nonterminals", "alternatives", "repetitions", "constraints", "lines", "branches",
            "chains", "values")
COUNTS = ("shapes", "outputs")
SPECS = ("icc", "jpg", "json", "ogg", "pcap", "php", "png", "woff2", "xml", "zlib")
lock = threading.Lock()


def sources(tag: str, where: str) -> str:
    """The `src` directory of a version: a path, the working tree copied now, or a commit."""
    if os.path.isdir(where):
        return where
    if where == "WORK":
        # Two experiments started in the same second each get a copy of their own.
        target = os.path.join(HOME, "snapshots",
                              f"work-{tag}-{time.strftime('%d%H%M%S')}-{os.getpid()}")
        os.makedirs(target)
        subprocess.run(["rsync", "-a", "--exclude", "__pycache__",
                        os.path.join(ROOT, "src"), target], check=True)
        return os.path.join(target, "src")
    commit = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short=8", where],
                            check=True, capture_output=True, text=True).stdout.strip()
    target = os.path.join(HOME, "snapshots", commit)
    if not os.path.isdir(os.path.join(target, "src")):
        os.makedirs(target, exist_ok=True)
        archive = subprocess.Popen(["git", "-C", ROOT, "archive", commit, "src"],
                                   stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", target], stdin=archive.stdout, check=True)
        archive.wait()
    return os.path.join(target, "src")


def on_battery() -> bool:
    """Whether the machine draws from its battery (macOS): it slows down as the battery
    runs low, to a third of its speed below about a tenth of the charge."""
    try:
        power = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout
    except OSError:
        return False
    return "Battery Power" in power


_PACE = "import time\nb = time.perf_counter()\nx = 0\nfor i in range(2000000):\n    x += i * i\nprint(time.perf_counter() - b)"


def pace() -> float | None:
    """The seconds a fixed loop takes in a process of its own, now: about 0.15 on the
    machine the experiments ran on when it has cores to spare, more when it is throttled
    or has more runs than cores."""
    try:
        return round(float(subprocess.run([sys.executable, "-c", _PACE], capture_output=True,
                                          text=True).stdout), 3)
    except (OSError, ValueError):
        return None


def blocked(below: int = 0) -> str | None:
    """Why no run may start now, if so."""
    if on_battery():
        return "the machine is on battery"
    rows = subprocess.run(["ps", "-axo", "rss=,command="], capture_output=True,
                          text=True).stdout.splitlines()
    running = "\n".join(row.split(None, 1)[-1] for row in rows)
    # What the memory guard counts (`memguard.sh`).
    held = sum(int(row.split(None, 1)[0]) for row in rows
               if re.search(r"fandango (fuzz|-m)", row)) // 1024
    if below and held >= below:
        return f"the Fandango runs hold {held} MB"
    # The run itself, not a shell whose command line happens to name it.
    if re.search(r"fuzz -f \S*png\.fan --algorithm simple", running):
        return "base Fandango's PNG run is going"
    if "memguard.sh" not in running:
        return "no memory guard is running"
    return None


def ceiling(process, megabytes: int, over: threading.Event) -> None:
    """Stop a run that holds more than `megabytes`, after having it write its stacks to its
    log (`snaprun.py` does so on SIGUSR1): what it was doing is what there is to fix."""
    while megabytes and not over.wait(1.0):
        held = subprocess.run(["ps", "-o", "rss=", "-p", str(process.pid)],
                              capture_output=True, text=True).stdout.strip()
        if held.isdigit() and int(held) > megabytes * 1024:
            process.past_ceiling = True
            try:
                os.kill(process.pid, signal.SIGUSR1)
                time.sleep(0.5)
                os.kill(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            return


def one(args, name: str, tag: str, src: str, arm: str, spec: str, asked: int,
        seed: int, own: tuple[str, ...] = ()) -> None:
    env = [*args.env, *own]
    out = os.path.join(HOME, name, tag, f"{spec}_{asked}_s{seed}")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fan = os.path.join(args.spec_dir, spec + ".fan")
    command = [os.path.join(ROOT, ".venv/bin/python"), os.path.join(ROOT, "scripts/snaprun.py"),
               src, "fandango", "fuzz", "-f", fan, "--algorithm", arm, "-n", str(asked),
               "--max-generations", "1000000", "--random-seed", str(seed),
               "--progress-bar", "off", "--format", "pickle", "--directory", out]
    began, wall = time.monotonic(), time.time()
    with open(out + ".log", "w") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                   env={**os.environ, "PYTHONHASHSEED": "1",
                                        **dict(item.split("=", 1) for item in env)})
        timer = threading.Timer(args.minutes * 60, process.terminate)
        timer.start()
        over = threading.Event()
        watch = threading.Thread(target=ceiling, args=(process, args.ceiling, over))
        watch.start()
        _pid, status, usage = os.wait4(process.pid, 0)
        timer.cancel()
        over.set()
        watch.join()
        process.returncode = os.waitstatus_to_exitcode(status)
    seconds = time.monotonic() - began
    slept = (time.time() - wall) - seconds
    made = sorted(os.path.getmtime(path) for path in glob.glob(os.path.join(out, "*.pickle")))
    row = {"name": name, "tag": tag, "arm": arm, "spec": spec, "asked": asked,
           "env": " ".join(env),
           "seed": seed, "exit": process.returncode, "seconds": round(seconds, 1),
           "first": round(made[0] - wall, 1) if made else None,
           "slept": round(slept) if slept > 5 else 0,
           "ceiling": bool(getattr(process, "past_ceiling", False)),
           "rss_mb": round(usage.ru_maxrss / (1 << 20)),
           "battery": on_battery(), "pace": pace()}
    counted = [stop for stop in (200, 1000) if stop < asked]
    # The outputs written by each time of `--at`, in seconds from the start of the run.
    timed = {at: sum(moment - wall <= at for moment in made) for at in args.at}
    stops = [str(stop) for stop in sorted({*counted, *timed.values()} - {0})] + ["0"]
    measured = subprocess.run(
        ["uv", "run", "--no-sync", "--with", "coverage", "python",
         os.path.join(ROOT, "scripts/cobertura.py"), fan, out, *stops],
        capture_output=True, text=True, cwd=ROOT)
    reports = [json.loads(line) for line in measured.stdout.splitlines()
               if line.startswith("{")]
    with lock, open(os.path.join(HOME, name, "results.jsonl"), "a") as results:
        if reports:
            end = max(reports, key=lambda report: report["samples"])
            for report in reports:
                if report["samples"] in counted or report is end:
                    results.write(json.dumps({**row, **report}) + "\n")
            for at, number in timed.items():
                if not number:
                    results.write(json.dumps({**row, "at": at, "samples": 0, "empty": True})
                                  + "\n")
                    continue
                # A file cut off when the run was stopped is not read: the nearest stop.
                report = min(reports, key=lambda report: abs(report["samples"] - number))
                results.write(json.dumps({**row, **report, "at": at}) + "\n")
        else:
            results.write(json.dumps({**row, "samples": 0, "unmeasured": True}) + "\n")
    if not args.keep:
        shutil.rmtree(out, ignore_errors=True)
    print(f"{time.strftime('%H:%M:%S')} {tag:10} {spec:6} asked {asked:6} seed {seed}: "
          f"{row['seconds']} s, exit {row['exit']}, {row['rss_mb']} MB", flush=True)


def run(args) -> None:
    os.makedirs(os.path.join(HOME, args.name), exist_ok=True)
    tags = []
    for item in args.tags:
        # NAME=WHERE[:ALGORITHM][%VAR=VALUE...]: the variables are this version's own.
        item, *own = item.split("%")
        tag, where = item.split("=", 1)
        where, _, arm = where.partition(":")
        tags.append((tag, sources(tag, where), arm or "tablao", tuple(own)))
    with open(os.path.join(HOME, args.name, "tags.json"), "w") as fp:
        json.dump({tag: [src, arm, list(own)] for tag, src, arm, own in tags}, fp)
    sets = [(spec, asked, seed) for asked in args.asked for spec in args.specs
            for seed in args.seeds]
    gate = threading.Semaphore(args.groups)

    def group(spec: str, asked: int, seed: int) -> None:
        with gate:
            while (why := blocked(args.below)) is not None:
                print(f"waiting: {why}", flush=True)
                time.sleep(20 if args.below else 60)
            side = [threading.Thread(target=one, args=(args, args.name, tag, src, arm, spec,
                                                       asked, seed, own))
                    for tag, src, arm, own in tags]
            # All at once, or `--side` at a time where their memory adds up to too much.
            size = args.side or len(side)
            for start in range(0, len(side), size):
                for thread in side[start:start + size]:
                    thread.start()
                for thread in side[start:start + size]:
                    thread.join()

    threads = [threading.Thread(target=group, args=item) for item in sets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def spread(values: list[float], digits: int = 0) -> str:
    if not values:
        return "-"
    middle = statistics.median(values)
    text = f"{middle:.{digits}f}"
    if min(values) != max(values):
        text += f" ({min(values):.{digits}f}-{max(values):.{digits}f})"
    return text


def table(args) -> None:
    rows = [json.loads(line) for line in open(os.path.join(HOME, args.name, "results.jsonl"))]
    tags = list(dict.fromkeys(row["tag"] for row in rows))
    cells: dict = collections.defaultdict(list)
    for row in rows:
        if row.get("unmeasured") or "at" in row:
            continue
        stop = row["samples"] if row["samples"] in (200, 1000) and row["samples"] < row[
            "asked"] else "end"
        cells[row["spec"], row["asked"], stop, row["tag"]].append(row)
    above: collections.Counter = collections.Counter()
    keys = sorted({key[:3] for key in cells}, key=lambda key: (key[1], str(key[2]), key[0]))
    for spec, asked, stop in keys:
        if args.stop is not None and str(stop) != str(args.stop):
            continue
        print(f"\n{spec}, asked {asked}, after {stop}")
        first = None
        for tag in tags:
            runs = cells.get((spec, asked, stop, tag), [])
            if not runs:
                continue
            # A measure added to cobertura.py after a run was measured is left out of it.
            measures = [measure for measure in MEASURES
                        if all(measure in run for run in runs)]
            values = {measure: [run[measure][0] for run in runs] for measure in measures}
            values.update({count: [run[count] for run in runs] for count in COUNTS})
            # Covered options and iteration counts that a single output holds.
            if all("held" in run for run in runs):
                values["alone"] = [run["held"][0] for run in runs]
            totals = {measure: runs[0][measure][1] for measure in measures}
            text = "  ".join(f"{measure[:5]} {spread(values[measure])}/{totals[measure]}"
                             for measure in measures)
            if "alone" in values:
                text += f"  alone {spread(values['alone'])}"
            text += "  " + "  ".join(f"{count} {spread(values[count])}" for count in COUNTS)
            invalid = sum(run["samples"] - run["valid"] for run in runs)
            times = "" if stop != "end" else (
                f"  {spread([run['seconds'] for run in runs], 1)} s"
                f"  {spread([run['rss_mb'] for run in runs])} MB")
            print(f"  {tag:10} n={len(runs)}  {text}{times}" + (
                f"  INVALID {invalid}" if invalid else "") + (
                "  SLEPT" if any(run["slept"] for run in runs) else ""))
            if first is None:
                first = values
                continue
            for measure in (*MEASURES, *COUNTS):
                if measure not in values or measure not in first:
                    continue
                if min(values[measure]) > max(first[measure]):
                    above[tag, stop, "above"] += 1
                elif max(values[measure]) < min(first[measure]):
                    above[tag, stop, "below"] += 1
                else:
                    above[tag, stop, "within"] += 1
    print(f"\nagainst {tags[0]} (every seed above, every seed below, or overlapping):")
    for (tag, stop, how), number in sorted(above.items(), key=str):
        print(f"  {tag} after {stop}: {how} in {number} measures")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    running = commands.add_parser("run")
    running.add_argument("name")
    running.add_argument("--tags", nargs="+", required=True)
    running.add_argument("--specs", nargs="+", default=list(SPECS))
    running.add_argument("--asked", nargs="+", type=int, default=[200, 1000])
    running.add_argument("--seeds", nargs="+", type=int, default=[1, 2, 3])
    running.add_argument("--groups", type=int, default=2)
    running.add_argument("--side", type=int, default=0)
    running.add_argument("--env", nargs="*", default=[])
    running.add_argument("--ceiling", type=int, default=0)
    running.add_argument("--below", type=int, default=0)
    running.add_argument("--minutes", type=float, default=30)
    running.add_argument("--spec-dir", default=os.path.join(CAMPAIGN, "specs_nopdf"))
    running.add_argument("--keep", action="store_true")
    running.add_argument("--at", nargs="*", type=float, default=[])
    running.set_defaults(action=run)
    showing = commands.add_parser("table")
    showing.add_argument("name")
    showing.add_argument("--stop")
    showing.set_defaults(action=table)
    arguments = parser.parse_args()
    arguments.action(arguments)
