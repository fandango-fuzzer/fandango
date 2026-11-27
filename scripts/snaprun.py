"""Run the fandango command line, or a script, against a snapshot of the sources.

    python scripts/snaprun.py SNAPSHOT_SRC fandango ARGS...
    python scripts/snaprun.py SNAPSHOT_SRC SCRIPT ARGS...

The development install is editable, so a run started from the checkout imports whatever the
checkout holds at that moment. A benchmark that takes hours is run from a snapshot instead
(`git archive HEAD src | tar -x -C DIR`, then SNAPSHOT_SRC is `DIR/src`), and the checkout can
be edited meanwhile.
"""

import faulthandler
import runpy
import signal
import sys

# SIGUSR1 writes the stack of every thread to the run's log: what a run was doing when it
# grew past its memory ceiling (`marcador.py --ceiling`).
faulthandler.register(signal.SIGUSR1, all_threads=True, chain=False)
snapshot = sys.argv[1]
# The editable install redirects `fandango` to the checkout before the path is searched.
sys.meta_path[:] = [finder for finder in sys.meta_path
                    if type(finder).__name__ != "ScikitBuildRedirectingFinder"]
sys.path[:] = [snapshot] + [path for path in sys.path
                            if not path.rstrip("/").endswith("/src")]
import fandango  # noqa: E402

assert fandango.__file__.startswith(snapshot), fandango.__file__
if sys.argv[2] == "fandango":
    sys.argv = ["fandango"] + sys.argv[3:]
    from fandango.cli import main

    sys.exit(main())
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
