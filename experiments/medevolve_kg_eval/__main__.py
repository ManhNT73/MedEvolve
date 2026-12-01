"""`python experiments/medevolve_kg_eval <experiment> <step> ...` from the repository root (paths in the options are
read from the current directory). Python puts this directory on sys.path, so `kg_eval` is importable; the
repository root is added for `medevolve` when the package is not installed."""

import sys
from importlib.util import find_spec
from pathlib import Path

if find_spec("medevolve") is None:
    sys.path.insert(1, str(Path(__file__).resolve().parents[2]))

from kg_eval.cli import run  # noqa: E402

run()
